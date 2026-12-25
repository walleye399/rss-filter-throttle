#!/usr/bin/env python3
"""RSS とメールマガジンをフィルタールールで振り分ける（さくらのIMAP 1アカウント内で完結）。

  RSS : feeds.txt の各フィード -> フィルタ a → b -> 該当しなければ N_ProcessedNewsletters、
        該当すれば除外フォルダへ(除外理由つき)
  メール: INBOX の全メッセージ -> フィルタ a -> 同上。INBOX は処理後に空になる
  後片付け: 除外フォルダ内の古いメッセージ(既定24時間)を削除

環境変数: CONFIG(既定 config.json) / DRY_RUN=1 で書き込み・削除・状態更新を一切しない
"""
import concurrent.futures as cf
import datetime as dt
import email
import email.header
import email.utils
import faulthandler
import hashlib
import html
import imaplib
import json
import multiprocessing as mp
import os
import re
import socket
import ssl
import sys
import time
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlparse

import feedparser
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import imaputil  # noqa: E402
import annotate  # noqa: E402
from annotate import LINK_STYLE, REASON_STYLE, annotate_raw, banner, dark_head, display_title, find_link, has_html  # noqa: E402
from filterlib import Msg, evaluate_chain  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent          # プログラム(公開リポジトリ)
DATA = Path(os.environ.get("DATA_DIR", str(ROOT)))   # ルール・feeds.txt・状態・ログ(非公開リポジトリ)
QUIET = os.environ.get("QUIET_LOG", "0") == "1"      # 1: 公開してよい行(件数など)だけをActionsのログに出す
DRY = os.environ.get("DRY_RUN", "0") == "1"
BASELINE = os.environ.get("BASELINE", "0") == "1"  # 1: RSSを配信せず「今ある記事は取得済み」として記録だけする(移行・復旧用)
STATE_PATH = DATA / "state" / "state.json"
SEEN_EXTRA = 300   # フィードから消えた記事のIDを、予備として残す件数（今フィードにある記事のIDは全部残す）
CONN_ERRORS = (imaplib.IMAP4.abort, ssl.SSLError, OSError, EOFError)
START = time.monotonic()
LIMIT = 25 * 60    # 実行時間の上限(秒)。config.json の run_limit_minutes で変更
JOB_LIMIT = 60     # 1フィードの取得+解析に使える上限(秒)。超えたらそのフィードの処理を強制終了する
UA = "Mozilla/5.0 (compatible; tb-migrate/2.0)"
detail, public = [], []  # detail: 非公開ログ(logs/last_run.md)用 / public: Actionsのログ・Summary用


def log(line=""):
    """詳細(件名・差出人・除外理由・URL等)。QUIET時はActionsのログに出さず、非公開ログにだけ残す。"""
    detail.append(line)
    if not QUIET:
        print(line, flush=True)
        public.append(line)


def pub(line=""):
    """公開しても問題ない行(件数・フォルダ名・エラー有無)。"""
    detail.append(line)
    print(line, flush=True)
    public.append(line)


def fail(name, e):
    log(f"\n❌ {name} が失敗: {e!r}")
    if QUIET:
        pub(f"\n❌ {name} が失敗 ({type(e).__name__})")


# ---------------------------------------------------------------- 共通
class ConnLost(Exception):
    """再接続しても IMAP サーバーとの接続が回復しなかった。"""


def out_of_time():
    return time.monotonic() - START > LIMIT


class Session:
    """IMAP接続を必要になった時に作り、切れていたら作り直す。"""

    def __init__(self, cfg):
        self.cfg, self._mb = cfg, None

    @property
    def mb(self):
        if self._mb is None:
            self._mb = imaputil.Mailbox(imaputil.connect(self.cfg["account"]), dry=DRY)
        return self._mb

    def close(self):
        if self._mb is not None:
            try:
                self._mb.im.logout()
            except Exception:
                pass
            self._mb = None

    def reconnect(self):
        self.close()
        return self.mb

    def ensure(self):
        """放置されて切られていないか確認し、切れていれば再接続する。"""
        if self._mb is not None:
            try:
                self._mb.im.noop()
            except CONN_ERRORS:
                self.reconnect()
        return self.mb

    def append(self, folder, flags, date, data):
        """APPEND。接続エラーなら1回だけ再接続して再試行、それでも駄目なら ConnLost。"""
        for attempt in (1, 2):
            try:
                mb = self.mb
                typ, resp = mb.im.append(mb.q(folder), flags, date, data)
                if typ != "OK":  # 容量超過などサーバーが拒否した場合(これは接続の問題ではない)
                    raise RuntimeError(f"APPENDが拒否されました: {typ}")
                return
            except CONN_ERRORS as e:
                if attempt == 2:
                    raise ConnLost(str(e))
                try:
                    self.reconnect()
                except CONN_ERRORS as e2:
                    raise ConnLost(str(e2))


def write_log():
    (DATA / "logs").mkdir(exist_ok=True)  # 詳細ログは非公開リポジトリ側に残す
    (DATA / "logs" / "last_run.md").write_text("\n".join(detail) + "\n", encoding="utf-8")


STATS_PATH = DATA / "stats" / "keyword_hits.json"        # {"a": {"キーワード": [累計件数, "最後に除外した日"]}}
SAMPLES_PATH = DATA / "stats" / "keyword_samples.json"   # {"a": {"キーワード": [["日時", "除外された件名"], ...(新しい順)]}}
DELETIONS_PATH = DATA / "stats" / "keyword_deletions.json"  # {"a": {"キーワード": {"all": "日時", "s": {"件名": "日時"}}}} ← ルール編集UIが書く(削除の依頼)
HIST_PATH = DATA / "stats" / "feed_history.json"           # {"runs": [実行ごとの要約...], "feeds": {URL: {"title","first","last_new","runs":[取得結果...]}}}
LIMITS_PATH = DATA / "stats" / "keyword_limits.json"     # {"default": 50, "keys": {"a": {"キーワード": 保管件数}}} ← ルール編集UIが書く
stats_hits, stats_samples, limits, stats_dirty = {}, {}, {"default": 50, "keys": {}}, False
feed_hist, hist_dirty = {"runs": [], "feeds": {}}, False


def jst_now(fmt="%Y-%m-%d %H:%M"):
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime(fmt)


def record_feed(url, title, ok, new, n, secs, err):
    """フィードごとの取得結果(直近10回と、日ごとの集計7日分)を記録する。new は新着の数、n はフィード内の記事の総数。"""
    global hist_dirty
    f = feed_hist["feeds"].setdefault(url, {"title": "", "first": jst_now("%Y-%m-%d"), "last_new": "", "runs": []})
    if title:
        f["title"] = title[:80]
    f["runs"].insert(0, {"t": jst_now(), "ok": ok, "new": new, "n": n, "sec": round(secs, 1), "err": (err or "")[:120]})
    del f["runs"][10:]
    if ok and new > 0:
        f["last_new"] = jst_now("%Y-%m-%d")
    # 日ごとの集計(直近7日分): その日の新着の合計と、取得の成功・失敗の回数
    days = f.setdefault("days", {})
    d = days.setdefault(jst_now("%Y-%m-%d"), {"new": 0, "ok": 0, "fail": 0, "err": ""})
    if ok:
        d["ok"] += 1
        d["new"] += new
    else:
        d["fail"] += 1
        d["err"] = (err or "")[:60]
    cutoff = (dt.datetime.now(dt.timezone(dt.timedelta(hours=9))) - dt.timedelta(days=6)).strftime("%Y-%m-%d")
    for k in [k for k in days if k < cutoff]:   # 7日より前の集計は消す
        del days[k]
    hist_dirty = True


def finish_hist(feeds, fs):
    """実行ごとの要約を記録し、feeds.txt から外れたフィードの履歴を消す。"""
    global hist_dirty
    now_urls = {u for u, _ in feeds}
    for u in [u for u in feed_hist["feeds"] if u not in now_urls]:
        del feed_hist["feeds"][u]
    feed_hist["runs"].insert(0, {"t": jst_now(), "feeds": len(feeds), "ok": fs["ok"], "fail": fs["fail"],
                                 "new": fs["new"], "skip": max(0, len(feeds) - fs["ok"] - fs["fail"])})
    del feed_hist["runs"][10:]
    hist_dirty = True


def limit_for(tag, kw):
    """キーワードごとの設定が、全体の初期値より優先される。"""
    return limits.get("keys", {}).get(tag, {}).get(kw, limits.get("default", 50))


def record_hits(r, subject=""):
    """除外が成功したとき、決め手になったキーワードを数え、件名を保管する(dry-run・基準化では呼ばない)。"""
    global stats_dirty
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d")
    kws = r.get("kws", [])
    if r.get("match") == "all" and len(kws) >= 2:
        # ANDのルール: 除外理由と同じ形で、決め手になった語の組み合わせを1件として数える(「親子 | 防災」)
        keys = [(kws[0][0], " | ".join(k for _, k in kws))]
    else:
        keys = kws
    for tag, kw in keys:
        e = stats_hits.setdefault(tag, {}).setdefault(kw, [0, ""])
        e[0] += 1
        e[1] = today
        lim = limit_for(tag, kw)
        if lim > 0 and subject:
            lst = stats_samples.setdefault(tag, {}).setdefault(kw, [])
            lst.insert(0, [dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S"), subject[:200]])
            del lst[lim:]
        stats_dirty = True


def _read(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def load_stats():
    """記録を読み込み、(1)UIからの削除の依頼、(2)保管件数の設定(減らした場合も)を、保管済みの件名に反映する。"""
    global stats_hits, stats_samples, limits, stats_dirty, feed_hist
    stats_hits, stats_samples = _read(STATS_PATH, {}), _read(SAMPLES_PATH, {})
    feed_hist = _read(HIST_PATH, {"runs": [], "feeds": {}})
    limits = _read(LIMITS_PATH, {"default": 50, "keys": {}})
    dels = _read(DELETIONS_PATH, {})
    for tag in list(stats_samples):
        for kw in list(stats_samples[tag]):
            orig = stats_samples[tag][kw]
            lst = [e if isinstance(e, list) else ["", e] for e in orig]   # 旧形式(件名だけ)も受け付ける
            d = dels.get(tag, {}).get(kw, {})
            at, one = d.get("all", ""), d.get("s", {})
            # 削除の依頼より後に記録された件名は残す(日時で比較)
            lst = [e for e in lst if not ((at and e[0] <= at) or (e[1] in one and e[0] <= one[e[1]]))]
            lim = limit_for(tag, kw)
            del lst[max(lim, 0):]
            if lst:
                stats_samples[tag][kw] = lst
            else:
                del stats_samples[tag][kw]
            if lst != orig:
                stats_dirty = True


def _dump(path, data):
    """1キーワード1行で保存(差分が見やすい)。"""
    path.parent.mkdir(exist_ok=True)
    tags, out = sorted(data), ["{"]
    for ti, tag in enumerate(tags):
        out.append(f"{json.dumps(tag)}:{{")
        items = sorted(data[tag].items())
        for ii, (kw, v) in enumerate(items):
            out.append(json.dumps(kw, ensure_ascii=False) + ":" + json.dumps(v, ensure_ascii=False) + ("," if ii < len(items) - 1 else ""))
        out.append("}" + ("," if ti < len(tags) - 1 else ""))
    out.append("}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _dump_hist(path, data):
    """1フィード1行で保存(差分が見やすい)。"""
    path.parent.mkdir(exist_ok=True)
    feeds = sorted(data["feeds"].items())
    lines = ['{"runs":' + json.dumps(data["runs"], ensure_ascii=False) + ",", '"feeds":{']
    lines += [json.dumps(u, ensure_ascii=False) + ":" + json.dumps(f, ensure_ascii=False) + ("," if i < len(feeds) - 1 else "")
              for i, (u, f) in enumerate(feeds)]
    path.write_text("\n".join(lines + ["}}"]) + "\n", encoding="utf-8")


def save_stats():
    global stats_dirty, hist_dirty
    if DRY:
        return
    if stats_dirty:
        _dump(STATS_PATH, stats_hits)
        _dump(SAMPLES_PATH, stats_samples)
        stats_dirty = False
    if hist_dirty:
        _dump_hist(HIST_PATH, feed_hist)
        hist_dirty = False


def load_state():
    return json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}


def save_state(state):
    save_stats()
    if DRY:
        return
    STATE_PATH.parent.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                          encoding="utf-8")


def dh(v):
    if v is None:
        return ""
    v = str(v)
    try:  # 生の8bitヘッダー(RFC2047でないUTF-8)への保険
        v = v.encode("ascii", "surrogateescape").decode("utf-8", "replace")
    except UnicodeError:
        pass
    try:
        return str(email.header.make_header(email.header.decode_header(v)))
    except Exception:
        return v


def oneline(s):
    """改行・連続する空白を1つの空白にまとめる。メールのヘッダーに改行は入れられないため。"""
    return " ".join(str(s or "").split())


def strip_html(s):
    return html.unescape(re.sub(r"<[^>]+>", " ", s or ""))


def build_rulesets(cfg, names):
    out = []
    for n in names:
        rs = cfg["rulesets"][n]
        rules = json.loads((DATA / rs["file"]).read_text(encoding="utf-8"))
        out.append({"tag": n, "rules": rules, "default_reject": rs["default_reject"],
                    "by_label": rs.get("by_label", {})})
    return out


# ---------------------------------------------------------------- RSS
def read_feeds(path):
    """feeds.txt -> [(url, {オプション})]。行末の「@browser」は、ブラウザ風の取得にする印。"""
    feeds = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            tok = s.split()
            feeds.append((tok[0], {t.lstrip("@").lower() for t in tok[1:] if t.startswith("@")}))
    return feeds


CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")


def http_get(url, headers, total=40, maxbytes=15_000_000):
    """合計 total 秒・maxbytes を超えたら打ち切る取得(少しずつ送られ続けても止まる)。"""
    t0 = time.monotonic()
    with requests.get(url, headers=headers, timeout=(10, 15), stream=True) as r:
        r.raise_for_status()
        buf = bytearray()
        for chunk in r.iter_content(65536):
            buf += chunk
            if len(buf) > maxbytes:
                raise RuntimeError("応答が大きすぎます")
            if time.monotonic() - t0 > total:
                raise TimeoutError(f"取得に{total}秒を超えました")
        return bytes(buf)


def fetch_browser(url):
    """bot判定でブロックされるサイト用: ブラウザ相当のヘッダー + Chrome風のTLS通信(curl_cffi)。"""
    u = urlparse(url)
    hdr = {"Accept": "application/rss+xml,application/xml;q=0.9,text/xml;q=0.8,*/*;q=0.7",
           "Accept-Language": "ja,en;q=0.8", "Referer": f"{u.scheme}://{u.netloc}/"}
    try:
        from curl_cffi import requests as creq
    except ImportError:
        creq = None
    if creq:
        r = creq.get(url, headers=hdr, impersonate="chrome", timeout=25)  # timeout は全体の上限
        r.raise_for_status()
        return r.content
    return http_get(url, {**hdr, "User-Agent": CHROME_UA})


def fetch_feed(url, browser=False):
    try:
        if browser:
            content = fetch_browser(url)
        else:
            content = http_get(url, {"User-Agent": UA})
        return url, feedparser.parse(content), None
    except Exception as e:  # 1フィードの失敗で全体を止めない
        return url, None, str(e)


def extract(d):
    """feedparser の結果から、使う項目だけを取り出した単純な辞書にする(別プロセスから受け渡せる形)。"""
    ents = []
    for e in d.entries:
        ents.append({
            "title": e.get("title", ""), "link": e.get("link", ""), "id": e.get("id"),
            "author": e.get("author"), "summary": e.get("summary", ""),
            "content": [{"value": c.get("value", "")} for c in (e.get("content") or [])][:1],
            "published_parsed": tuple(e["published_parsed"]) if e.get("published_parsed") else None,
            "updated_parsed": tuple(e["updated_parsed"]) if e.get("updated_parsed") else None,
        })
    return {"title": d.feed.get("title"), "entries": ents}


def _worker(url, browser, conn):
    try:
        u, d, err = fetch_feed(url, browser)
        conn.send(("err", err) if err or d is None else ("ok", extract(d)))
    except BaseException as e:  # noqa: BLE001
        try:
            conn.send(("err", repr(e)))
        except Exception:
            pass
    finally:
        conn.close()


def fetch_killable(url, browser=False):
    """1フィードを別プロセスで取得・解析し、JOB_LIMIT 秒で強制終了する。
    DNS・TLS・応答の遅延・巨大/不正なXMLの解析など、どこで止まっても呼び出し元は止まらない。
    -> ({'title','entries'} | None, err | None, 所要秒)"""
    ctx = mp.get_context("fork")
    parent, child = ctx.Pipe(duplex=False)
    p = ctx.Process(target=_worker, args=(url, browser, child), daemon=True)
    t0 = time.monotonic()
    p.start()
    child.close()
    res = None
    while res is None:
        if parent.poll(0.1):
            try:
                kind, payload = parent.recv()
                res = (payload, None) if kind == "ok" else (None, payload)
            except EOFError:
                res = (None, "取得プロセスが異常終了しました")
        elif not p.is_alive() and not parent.poll():
            res = (None, "取得プロセスが異常終了しました")
        elif time.monotonic() - t0 > JOB_LIMIT:
            res = (None, f"{JOB_LIMIT}秒で打ち切りました(取得または解析が終わらない)")
    if p.is_alive():
        p.terminate()
        p.join(2)
        if p.is_alive():
            p.kill()
    else:
        p.join(1)
    parent.close()
    return res[0], res[1], time.monotonic() - t0


def entry_dt(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    return dt.datetime(*t[:6], tzinfo=dt.timezone.utc) if t else None


def build_rss_message(e, feed_title, link, reason=None):
    title = oneline(html.unescape(e.get("title", ""))) or "(無題)"
    feed_title, link, reason = oneline(feed_title), oneline(link), oneline(reason) if reason else reason
    author = oneline(e.get("author")) or feed_title
    content = (e["content"][0].get("value", "") if e.get("content") else "") or e.get("summary", "")
    eid = e.get("id") or link or title
    m = EmailMessage()
    m["Subject"] = title
    m["From"] = email.utils.formataddr((author, "rss@feed.invalid"))
    m["To"] = "rss@feed.invalid"
    d = entry_dt(e) or dt.datetime.now(dt.timezone.utc)
    m["Date"] = email.utils.format_datetime(d)
    m["Message-ID"] = f"<{hashlib.sha1(eid.encode()).hexdigest()}@rss.feed.invalid>"
    m["X-Feed"] = feed_title
    pre_t = pre_h = ""
    if reason:
        m["X-Exclusion-Reason"] = reason
        pre_t = f"{banner(reason)}\n{'-' * 30}\n\n"
        pre_h = f'<div class="tbreason" style="{REASON_STYLE}">' + html.escape(banner(reason)) + "</div>"
    m.set_content(pre_t + strip_html(content) + (f"\n\n{link}" if link else ""))
    # タイトルのリンク: 白文字・濃い帯・文字サイズ +3pt（calc未対応のクライアントは 1.3em にフォールバック）
    link_style = LINK_STYLE
    m.add_alternative(f'{dark_head()}{pre_h}<p><a href="{html.escape(link or "")}" class="tbband" style="{link_style}">'
                      f'<font color="#ffffff">{html.escape(title)}</font></a></p>{content}',
                      subtype="html")
    if link:  # set_content() が Content-* ヘッダーを消すので最後に付ける
        m["Content-Base"] = link
    return m, d


def run_rss(cfg, S, state):
    c = cfg["rss"]
    rulesets = build_rulesets(cfg, c["rulesets"])
    icase = cfg.get("regex_ignore_case", False)
    keep_folder = cfg["processed_folder"]
    feeds = read_feeds(DATA / c["feeds_file"])
    bhosts = set(c.get("browser_hosts", []))
    seen = state.setdefault("rss", {}).setdefault("seen", {})
    max_age = dt.timedelta(hours=c.get("first_run_max_age_hours", 24))
    max_deliver = c.get("max_deliver_per_run", 300)
    # 分散実行: フィードの取得開始を feed_interval 秒ずつ、同じサイトは host_interval 秒ずつ空ける
    feed_int, host_int = c.get("feed_interval_seconds", 20), c.get("host_interval_seconds", 90)
    if DRY or BASELINE:  # 確認・復旧用の実行は、待たずに一気に処理する
        feed_int = host_int = 0
    now = dt.datetime.now(dt.timezone.utc)
    pub(f"\n## RSS ({len(feeds)}フィード)" + ("（基準化: 配信せず、今ある記事を取得済みにします）" if BASELINE else ""))

    stats = {"keep": 0, "reject": 0, "skip_old": 0, "err": 0}
    delivered, stop = 0, None
    t_rss = time.monotonic()
    fs = {"ok": 0, "fail": 0, "new": 0}   # 実行ごとの要約用
    rec = not DRY and not BASELINE

    def process(n, url, d, err, secs, browser):
        nonlocal delivered, stop
        if secs > 15:
            log(f"- ⏱ 遅いフィード: {url} ({secs:.0f}秒)")
            if QUIET:
                pub(f"- ⏱ feeds.txt の {n} 番目のフィードの取得に {secs:.0f} 秒" + ("（ブラウザ風）" if browser else ""))
        if err or d is None:
            stats["err"] += 1
            log(f"- ⚠ 取得失敗: {url} ({err})")
            fs["fail"] += 1
            if rec:
                record_feed(url, "", False, 0, 0, secs, err)
            if QUIET:
                pub(f"- ⚠ 取得失敗: feeds.txt の {n} 番目のフィード" + (" (時間切れ)" if re.search("打ち切り|時間切れ", str(err)) else ""))
            return
        ftitle = d.get("title") or url
        first = url not in seen
        old = seen.get(url, [])
        old_set = set(old)
        cur_ids, todo = [], []
        for e in d["entries"]:
            link = e.get("link", "")
            eid = e.get("id") or link or e.get("title", "")
            cur_ids.append(eid)
            if eid in old_set:
                continue
            ed = entry_dt(e)
            if first and ed and now - ed > max_age:
                stats["skip_old"] += 1
                continue
            todo.append((ed or now, eid, e, link))
        fs["ok"] += 1
        fs["new"] += len(todo)
        if rec:
            record_feed(url, d.get("title"), True, len(todo), len(d["entries"]), secs, "")
        if BASELINE:
            if not DRY:
                seen[url] = list(dict.fromkeys(cur_ids))
                save_state(state)
            stats["skip_old"] += len(todo)
            return
        done, ensured = set(), False
        for _, eid, e, link in sorted(todo, key=lambda x: x[0]):
            if out_of_time():
                stop = "実行時間の上限に達したため、残りは次回に回します"
            elif delivered >= max_deliver:
                stop = f"1回の配信上限({max_deliver}件)に達したため、残りは次回に回します"
            if stop:
                break
            title = oneline(html.unescape(e.get("title", "")))  # Thunderbirdと同様、件名の改行は空白にして判定する
            body_fn = lambda e=e: strip_html((e.get("content") or [{}])[0].get("value", "")
                                             or e.get("summary", ""))
            msg = Msg(subject=title, from_=f"{ftitle} {e.get('author', '')}",
                      content_base=link, body=body_fn)
            r = evaluate_chain(rulesets, msg, icase)
            try:
                if not DRY and not ensured:
                    S.ensure()  # 取得の合間に接続が切られていないか確認(切れていれば再接続)
                    ensured = True
                if r["result"] == "keep":
                    if not DRY:
                        m, mdt = build_rss_message(e, ftitle, link)
                        S.append(keep_folder, None, imaplib.Time2Internaldate(mdt.timestamp()), m.as_bytes())
                    stats["keep"] += 1
                    log(f"- ✅ [{ftitle}] {title}")
                else:
                    if not DRY:
                        m, _ = build_rss_message(e, ftitle, link, r["reason"])
                        # 日付は付けない = 追加した時刻が保管期限の起点になる
                        S.append(r["folder"], r"(\Seen)", None, m.as_bytes())
                    stats["reject"] += 1
                    if not DRY and not BASELINE:
                        record_hits(r, title)
                    log(f"- 🚫 [{ftitle}] {title} → {r['folder']} ← {r['reason']} (フィルタ{r['tag']})")
                done.add(eid)
                delivered += 1
            except ConnLost as ex_:
                stats["err"] += 1
                log(f"- ⚠ 接続が回復しないため中断: {ex_}")
                stop = "メールサーバーとの接続が切れたため、残りは次回に回します"
                break
            except Exception as ex_:
                stats["err"] += 1
                log(f"- ⚠ 配信失敗(次回再試行): {title} ({ex_})")
        if not DRY:
            # 配信できなかった記事は「処理済み」にしない。フィードに今ある記事のIDは切り詰めずに全部残す
            pending = {eid for _, eid, _, _ in todo} - done
            cur = list(dict.fromkeys(cur_ids))
            cur_set = set(cur)
            seen[url] = [i for i in cur if i not in pending] + \
                        [i for i in old if i not in cur_set and i not in pending][:SEEN_EXTRA]
            save_state(state)  # フィードごとに保存(途中で止まっても進捗が残る)

    # 取得開始が最も早く許される(=同じサイトを連続させない)フィードから順に処理する
    pending_idx = list(range(len(feeds)))
    host_of = lambda i: urlparse(feeds[i][0]).hostname
    last_start, host_last = None, {}
    allowed = lambda i: max(host_last.get(host_of(i), -1e9) + host_int,
                            (last_start + feed_int) if last_start is not None else -1e9)
    while pending_idx and not stop:
        i = min(pending_idx, key=lambda k: (allowed(k), k))
        pending_idx.remove(i)
        while time.monotonic() < allowed(i) and not out_of_time():
            time.sleep(min(1.0, max(0.0, allowed(i) - time.monotonic())))
        if out_of_time():
            stop = "実行時間の上限に達したため、残りは次回に回します"
            break
        url, opts = feeds[i]
        browser = "browser" in opts or urlparse(url).hostname in bhosts
        last_start = time.monotonic()
        host_last[host_of(i)] = last_start
        d, err, secs = fetch_killable(url, browser)
        process(i + 1, url, d, err, secs, browser)
    if rec:
        finish_hist(feeds, fs)
    if stop:
        pub(f"⏱ {stop}")
    pub(f"\nRSSの処理時間: {time.monotonic() - t_rss:.0f}秒")
    pub(f"結果: 残す {stats['keep']} / 除外 {stats['reject']} / 初回スキップ(古い) {stats['skip_old']} / エラー {stats['err']}")


# ---------------------------------------------------------------- メール
def run_mail(cfg, S):
    mb = S.ensure()
    c = cfg["mail"]
    rulesets = build_rulesets(cfg, c["rulesets"])
    icase = cfg.get("regex_ignore_case", False)
    keep_folder = cfg["processed_folder"]
    im = mb.im
    pub(f"\n## メール ({c.get('source_folder', 'INBOX')})")
    typ, _ = im.select(mb.q(c.get("source_folder", "INBOX")), readonly=DRY)
    if typ != "OK":
        raise RuntimeError("受信フォルダを開けません")
    typ, data = im.uid("SEARCH", None, "ALL")
    uids = data[0].split() if data and data[0] else []
    stats = {"keep": 0, "reject": 0, "err": 0}
    changed = False
    for u in uids:
        if out_of_time():
            pub("⏱ 実行時間の上限に達したため、残りは次回に回します")
            break
        uid = u.decode()
        typ, d = im.uid("FETCH", uid, "(FLAGS INTERNALDATE BODY.PEEK[])")
        if typ != "OK" or not d or not isinstance(d[0], tuple):
            stats["err"] += 1
            continue
        raw = d[0][1]
        meta = d[0][0].decode("ascii", "replace") + " " + " ".join(
            x.decode("ascii", "replace") for x in d[1:] if isinstance(x, bytes))
        fm = re.search(r"FLAGS \(([^)]*)\)", meta)
        dm = re.search(r'INTERNALDATE "([^"]+)"', meta)
        flags = [f for f in (fm.group(1).split() if fm else []) if f.lower() not in ("\\recent", "\\deleted")]
        flag_str = "(" + " ".join(flags) + ")" if flags else None
        idate = f'"{dm.group(1)}"' if dm else None
        m = email.message_from_bytes(raw)
        subj, frm = dh(m["Subject"]), dh(m["From"])

        def body_fn(m=m):
            texts = []
            for part in m.walk():
                if part.is_multipart() or part.get_content_disposition() == "attachment":
                    continue
                ct = part.get_content_type()
                if ct in ("text/plain", "text/html"):
                    pl = part.get_payload(decode=True) or b""
                    try:
                        s = pl.decode(part.get_content_charset() or "utf-8", "replace")
                    except LookupError:
                        s = pl.decode("utf-8", "replace")
                    texts.append(strip_html(s) if ct == "text/html" else s)
            return "\n".join(texts)

        url = find_link(raw)  # 本文中の「ブラウザで見る」系リンク(無ければ最初のリンク)
        ttl = display_title(raw, subj, url) if url else subj   # 件名が「...」で切れていれば、本文の完全なタイトルで補う
        # 判定・除外理由・保管する件名には、補ったタイトルを使う(補えなければ、受信した件名のまま)
        r = evaluate_chain(rulesets, Msg(subject=ttl, from_=frm, body=body_fn), icase)
        try:
            if r["result"] == "keep":
                stats["keep"] += 1
                log(f"- ✅ {frm} / {subj}" + (f"\n  🔗 {url}" if url else "") + (f"\n  ✎ 補った件名(判定・帯に使用): {ttl}" if ttl != subj else ""))
                if not DRY:
                    if url or (annotate.DARK_MODE != "off" and has_html(raw)):
                        # 青い帯のリンク・暗い背景のCSSを入れて入れ直す(未読などのフラグ・受信日時は引き継ぐ)
                        typ, _ = im.append(mb.q(keep_folder), flag_str, idate,
                                           annotate_raw(raw, subject=ttl, url=url))
                        if typ != "OK":
                            raise RuntimeError("APPEND失敗")
                    else:
                        typ, _ = im.uid("COPY", uid, mb.q(keep_folder))  # フラグ(未読)は保持される
                        if typ != "OK":
                            raise RuntimeError("COPY失敗")
                    im.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")
                    changed = True
            else:
                stats["reject"] += 1
                log(f"- 🚫 {frm} / {subj} → {r['folder']} ← {r['reason']} (フィルタ{r['tag']})"
                    + (f"\n  ✎ 補った件名(判定・帯に使用): {ttl}" if ttl != subj else ""))
                if not DRY:
                    try:
                        new_raw = annotate_raw(raw, r["reason"], ttl, url)
                    except Exception as ex_:  # 埋め込み失敗時はヘッダー追記だけで保存
                        log(f"  (本文への理由埋め込みに失敗: {ex_!r})")
                        hdr = "X-Exclusion-Reason: " + str(email.header.Header(r["reason"], "utf-8")) + "\r\n"
                        new_raw = hdr.encode("ascii", "replace") + raw
                    typ, _ = im.append(mb.q(r["folder"]), r"(\Seen)", None, new_raw)
                    if typ != "OK":
                        raise RuntimeError("APPEND失敗")
                    record_hits(r, ttl)
                    im.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")
                    changed = True
        except CONN_ERRORS as ex_:
            stats["err"] += 1
            log(f"  ⚠ 接続が切れたため中断: {ex_}")
            pub("⚠ メールサーバーとの接続が切れたため、残りは次回に回します")
            break
        except Exception as ex_:
            stats["err"] += 1
            log(f"  ⚠ 移動失敗(次回再試行): {ex_}")
    if changed:
        im.expunge()
    pub(f"\n結果: 残す {stats['keep']} / 除外 {stats['reject']} / エラー {stats['err']}")


# ---------------------------------------------------------------- 後片付け
def run_purge(cfg, S):
    mb = S.ensure()
    hours = cfg.get("retention_hours", 24)
    folders = set()
    for rs in cfg["rulesets"].values():
        folders.add(rs["default_reject"])
        folders.update(rs.get("by_label", {}).values())
    pub(f"\n## 除外フォルダの掃除 ({hours}時間より古いものを削除)")
    for f in sorted(folders):
        try:
            n = imaputil.purge_older_than(mb, f, hours, dry=DRY)
            pub(f"- {f}: {n}件" + (" (DRY RUN: 削除せず)" if DRY and n else ""))
        except Exception as e:
            log(f"- ⚠ {f}: 失敗 {e!r}")
            if QUIET:
                pub(f"- ⚠ {f}: 失敗 ({type(e).__name__})")
    # ゴミ箱: 受信日時が trash_retention_hours 時間より古いものを削除（0 / null で無効）
    th = cfg.get("trash_retention_hours", 24)
    if th:
        try:
            real = mb.find_trash(cfg.get("trash_folder"))
            protected = {"INBOX", mb.name(cfg["processed_folder"]), *(mb.name(f) for f in folders)}
            if real is None:
                pub("- ⚠ ゴミ箱フォルダが見つかりません（config.json の trash_folder で指定してください）")
            elif real in protected:
                pub("- ⚠ ゴミ箱に指定されたフォルダが受信箱・処理済み・除外フォルダと同じです。削除しません")
            else:
                n = imaputil.purge_real(mb, real, th, dry=DRY)
                pub(f"- ゴミ箱({real}): {n}件（{th}時間より古いもの）" + (" (DRY RUN: 削除せず)" if DRY and n else ""))
        except Exception as e:
            log(f"- ⚠ ゴミ箱: 失敗 {e!r}")
            if QUIET:
                pub(f"- ⚠ ゴミ箱: 失敗 ({type(e).__name__})")


# ---------------------------------------------------------------- main
def main():
    cfg = json.loads((DATA / os.environ.get("CONFIG", "config.json")).read_text(encoding="utf-8"))
    load_stats()
    annotate.DARK_MODE = cfg.get("dark_mode", "auto")  # auto / always / off
    annotate.SKIP_HOSTS = (cfg.get("mail") or {}).get("skip_link_hosts", ["blogtrottr.com"])
    state = load_state()
    pub(f"# 実行ログ {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC" + (" (DRY RUN)" if DRY else ""))
    failed = False
    global LIMIT, JOB_LIMIT
    LIMIT = cfg.get("run_limit_minutes", 25) * 60
    JOB_LIMIT = (cfg.get("rss") or {}).get("feed_timeout_seconds", 60)
    # 想定外の場所で止まっても、上限+2分で必ず終了する。終了時に「どこで止まっていたか」(スタックトレース)を公開ログに出す
    faulthandler.dump_traceback_later(int(LIMIT) + 120, exit=True)
    S = Session(cfg)
    steps = []
    if cfg.get("mail"):  # 件数が少なく急ぐメールを先に処理する
        steps.append(("メール", lambda: run_mail(cfg, S)))
    steps.append(("掃除", lambda: run_purge(cfg, S)))
    if cfg.get("rss"):  # 時間のかかるRSSは最後
        steps.append(("RSS", lambda: run_rss(cfg, S, state)))
    for name, fn in steps:
        try:
            fn()
        except Exception as e:
            failed = True
            fail(name, e)
        write_log()
    save_state(state)
    save_stats()
    S.close()
    faulthandler.cancel_dump_traceback_later()
    sp = os.environ.get("GITHUB_STEP_SUMMARY")
    if sp:
        Path(sp).write_text("\n".join(public) + "\n", encoding="utf-8")
    write_log()
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
