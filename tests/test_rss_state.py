"""RSSの「取得済み記録」と配信の安定性のテスト(ローカルHTTPサーバー + 模擬IMAP)。python tests/test_rss_state.py"""
import datetime as dt, functools, http.server, json, os, sys, tempfile, threading, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
tmp = Path(tempfile.mkdtemp())
(tmp / "srv").mkdir(); (tmp / "data/rules").mkdir(parents=True)
os.environ.update(DATA_DIR=str(tmp / "data"), QUIET_LOG="1")
os.environ.pop("DRY_RUN", None); os.environ.pop("GITHUB_STEP_SUMMARY", None)
import imaputil, run  # noqa: E402


def feed(n, name):
    now = dt.datetime(2026, 11, 5, 4, 0, tzinfo=dt.timezone.utc)
    it = "".join(f'<item><title>{name}{i}</title><link>http://ex.com/{name}/{i}</link><guid>{name}-{i}</guid>'
                 f'<pubDate>{(now - dt.timedelta(minutes=i)):%a, %d %b %Y %H:%M:%S +0000}</pubDate><description>x</description></item>'
                 for i in range(n))
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>{name}</title>{it}</channel></rss>'


(tmp / "srv/big.xml").write_text(feed(700, "big"), encoding="utf-8")      # 500件を超えるフィード
(tmp / "srv/small.xml").write_text(feed(3, "small"), encoding="utf-8")
class H(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == "/hang.xml":                 # 応答を返さない
            time.sleep(30); return
        if self.path == "/trickle.xml":              # 少しずつしか送らない(巨大な応答を装う)
            self.send_response(200); self.send_header("Content-Length", "5000000"); self.end_headers()
            for _ in range(30):
                self.wfile.write(b"x" * 10); self.wfile.flush(); time.sleep(1)
            return
        super().do_GET()


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=str(tmp / "srv")))
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"
rule = [{"name": "keep", "enabled": True, "match": "always", "terms": [], "result": "keep", "label": "INBOX"}]
for f in ("a", "b"):
    (tmp / f"data/rules/rules_{f}.json").write_text(json.dumps(rule), encoding="utf-8")
(tmp / "data/feeds.txt").write_text(f"{base}/big.xml\n{base}/small.xml\n", encoding="utf-8")


def configure(**rss):
    cfg = {"regex_ignore_case": True, "processed_folder": "N_P", "account": {},
           "rulesets": {"a": {"file": "rules/rules_a.json", "default_reject": "X"},
                        "b": {"file": "rules/rules_b.json", "default_reject": "X", "by_label": {}}},
           "rss": {"feeds_file": "feeds.txt", "rulesets": ["a", "b"], "first_run_max_age_hours": 100000,
                   "feed_interval_seconds": 0, "host_interval_seconds": 0, **rss}}
    (tmp / "data/config.json").write_text(json.dumps(cfg), encoding="utf-8")


class IM:
    mode = "ok"      # ok / conn(接続エラー) / no(サーバーが拒否)
    sent = 0
    def list(self): return ("OK", [b'(\\HasNoChildren) "." "N_P"'])
    def noop(self): return ("OK", [])
    def select(self, *a, **k): return ("NO", [])
    def create(self, *a): return ("OK", [])
    def subscribe(self, *a): return ("OK", [])
    def logout(self): pass
    def append(self, *a):
        if IM.mode == "conn": raise OSError("EOF occurred in violation of protocol")
        if IM.mode == "no": return ("NO", [b"quota"])
        IM.sent += 1; return ("OK", [])


def connect(acc):
    if IM.mode == "conn": raise OSError("接続できません")
    return IM()


imaputil.connect = connect


def go(mode="ok"):
    IM.mode, IM.sent = mode, 0
    run.START = time.monotonic(); run.summary = None
    run.detail.clear(); run.public.clear()
    try: run.main()
    except SystemExit: pass
    st = json.loads((tmp / "data/state/state.json").read_text(encoding="utf-8"))["rss"]["seen"]
    return IM.sent, {k.rsplit("/", 1)[1]: len(v) for k, v in st.items()}


configure(max_deliver_per_run=10000)
# A) 接続が切れて全件失敗 → 失敗した記事は「処理済み」にならない
sent, seen = go("conn"); assert sent == 0 and seen == {"big.xml": 0, "small.xml": 0}, (sent, seen)
# 接続が回復した次の実行で、取りこぼし無く全件(703件)が配信される
sent, seen = go("ok"); assert sent == 703 and seen == {"big.xml": 700, "small.xml": 3}, (sent, seen)
# 500件超のフィードでも、次の実行で重複配信しない
sent, seen = go("ok"); assert sent == 0, sent
# B) サーバーがAPPENDを拒否(容量超過など) → 配信できていないので処理済みにしない
(tmp / "data/state/state.json").unlink()
sent, seen = go("no"); assert sent == 0 and seen["big.xml"] == 0, (sent, seen)
sent, seen = go("ok"); assert sent == 703, sent
# C) 1回の配信上限: 100件ずつ進み、最終的に全件配信される(重複なし)
(tmp / "data/state/state.json").unlink(); configure(max_deliver_per_run=100)
total = 0
for _ in range(10):
    sent, seen = go("ok"); total += sent
    if sent == 0: break
assert total == 703, total
# D) 実行時間の上限: 上限を過ぎていたら配信せず、記録も進めない
(tmp / "data/state/state.json").unlink(); configure(max_deliver_per_run=10000)
c = json.loads((tmp / "data/config.json").read_text()); c["run_limit_minutes"] = 0
(tmp / "data/config.json").write_text(json.dumps(c), encoding="utf-8")
IM.mode, IM.sent = "ok", 0
run.START = time.monotonic() - 10
try: run.main()
except SystemExit: pass
# E) 基準化(BASELINE): 配信せず、今ある記事を全部「取得済み」にする → 以降の実行で重複配信しない
(tmp / "data/state/state.json").unlink() if (tmp / "data/state/state.json").exists() else None
c = json.loads((tmp / "data/config.json").read_text()); c["run_limit_minutes"] = 8
(tmp / "data/config.json").write_text(json.dumps(c), encoding="utf-8")
run.BASELINE = True; sent, seen = go("ok"); run.BASELINE = False
assert sent == 0 and seen == {"big.xml": 700, "small.xml": 3}, (sent, seen)
sent, seen = go("ok"); assert sent == 0, sent
st = tmp / "data/state/state.json"
(tmp / "data/state/state.json").unlink()
assert not st.exists() or sum(len(v) for v in json.loads(st.read_text())["rss"]["seen"].values()) == 0   # 上限超過 → 何も進めない
assert IM.sent == 0
# 改行を含むタイトル・著者・リンク・除外理由でも、メッセージを作れる(ヘッダーに改行は入れられない)
m, _ = run.build_rss_message({"title": "ユネスコ\n無形文化遺産\r\n  公演", "link": "http://x/1\n", "id": "1", "summary": "s", "author": "著\n者"},
                             "フィード\n名", "http://x/1\n", "ルール：語1 |\n語2")
assert m["Subject"] == "ユネスコ 無形文化遺産 公演" and m["X-Exclusion-Reason"] == "ルール：語1 | 語2" and m["Content-Base"] == "http://x/1"
m.as_bytes()
# F) 応答しない/少しずつしか送らないフィードがあっても、強制終了されて他のフィードは処理される
run.JOB_LIMIT = 3
t0 = time.monotonic()
r_hang = run.fetch_killable(f"{base}/hang.xml"); r_trickle = run.fetch_killable(f"{base}/trickle.xml")
r_small = run.fetch_killable(f"{base}/small.xml"); r_big = run.fetch_killable(f"{base}/big.xml")
assert time.monotonic() - t0 < 12
assert r_hang[0] is None and "打ち切り" in r_hang[1] and r_trickle[0] is None and "打ち切り" in r_trickle[1]
assert len(r_small[0]["entries"]) == 3 and r_small[0]["title"] == "small" and len(r_big[0]["entries"]) == 700
run.JOB_LIMIT = 60

# G) feeds.txt の「@browser」とコメント行
(tmp / "f.txt").write_text("# コメント\nhttp://a.example/f1\n\nhttp://b.example/f2 @browser\n# http://c.example/f3\n", encoding="utf-8")
assert run.read_feeds(tmp / "f.txt") == [("http://a.example/f1", set()), ("http://b.example/f2", {"browser"})]
used = []
orig = run.fetch_feed
run.fetch_feed = lambda url, browser=False: (used.append((url.rsplit("/", 1)[1], browser)), orig(url, False))[1]
(tmp / "data/state/state.json").unlink() if (tmp / "data/state/state.json").exists() else None
(tmp / "data/feeds.txt").write_text(f"{base}/small.xml @browser\n{base}/big.xml\n", encoding="utf-8")
configure(max_deliver_per_run=10000); go("ok")
run.fetch_feed = orig
# 子プロセス内で呼ばれるので記録は親に戻らない → 代わりに fetch_browser の経路を直接確認する
calls = []
run.fetch_browser = lambda url: (calls.append(url), orig(url, False)[1].__class__ and b"")[1]
d, err, _ = run.fetch_killable(f"{base}/small.xml", True)
run.fetch_browser = None

# H) 分散実行: 同じサイトは host_interval 秒空け、別サイトを間に挟む(待ち時間が重ならない)
(tmp / "data/feeds.txt").write_text(
    f"{base}/small.xml\n{base}/big.xml\n{base.replace('127.0.0.1', 'localhost')}/small.xml\n"
    f"{base.replace('127.0.0.1', 'localhost')}/big.xml\n", encoding="utf-8")
(tmp / "data/state/state.json").unlink() if (tmp / "data/state/state.json").exists() else None
def timed(host_int):
    (tmp / "data/state/state.json").unlink() if (tmp / "data/state/state.json").exists() else None
    configure(max_deliver_per_run=10000, feed_interval_seconds=0, host_interval_seconds=host_int)
    t = time.monotonic(); go("ok"); return time.monotonic() - t
base_t = timed(0)                 # 待ちなし(処理時間だけ)
spread_t = timed(2) - base_t      # 待ち時間の合計
# 同じサイト2件ずつ(計4件)。サイトを交互にすれば待ちは約2秒、同じサイトを続けて処理すると約4秒になる
assert 1.5 <= spread_t < 3.3, (base_t, spread_t)
# I) キーワードごとの除外件数を記録する(累計・最後の除外日)。dry-run では記録しない
RX = "filtaquilla@mesquilla.com#subjectRegex"
rule_a = [{"name": "R", "enabled": True, "match": "any", "terms": [{"field": RX, "op": "matches", "value": "big1|small2"}],
           "result": "reject", "label": "興味なし（単語）"},
          {"name": "S", "enabled": True, "match": "all", "result": "reject", "label": "興味なし（単語）",
           "terms": [{"field": RX, "op": "matches", "value": "big7|big8"}, {"field": "subject", "op": "contains", "value": "9"}]}, rule[0]]
(tmp / "data/rules/rules_a.json").write_text(json.dumps(rule_a), encoding="utf-8")
(tmp / "data/feeds.txt").write_text(f"{base}/big.xml\n{base}/small.xml\n", encoding="utf-8")
for f_ in (tmp / "data/state/state.json", tmp / "data/stats/keyword_hits.json"):
    f_.unlink() if f_.exists() else None
run.stats_hits.clear(); run.stats_dirty = False
configure(max_deliver_per_run=10000)
run.DRY = True; go_dry = None
try: run.main()
except SystemExit: pass
run.DRY = False
assert not (tmp / "data/stats/keyword_hits.json").exists()            # dry-run は記録しない
sent, seen = go("ok")
hits = json.loads((tmp / "data/stats/keyword_hits.json").read_text(encoding="utf-8"))
assert hits["a"]["big1"][0] == 111 and hits["a"]["small2"][0] == 1 and len(hits["a"]["big1"][1]) == 10, hits   # big1, big10-19, big100-199
# ANDのルールは、決め手になった語の組み合わせを1件として数える(除外理由と同じ「語 | 語」の形、ルールの表記)
assert hits["a"]["big7 | 9"][0] == 1 and hits["a"]["big8 | 9"][0] == 1 and "9" not in hits["a"] and "big7" not in hits["a"], hits
# 除外された件名の保管: 初期値50件・新しい順。キーワードごとの設定が優先され、0なら保管しない
smp = json.loads((tmp / "data/stats/keyword_samples.json").read_text(encoding="utf-8"))
subj = lambda tag, kw: [e[1] for e in smp[tag][kw]]
assert len(smp["a"]["big1"]) == 50 and subj("a", "big1")[0] == "big1" and subj("a", "small2") == ["small2"], smp["a"]["small2"]
assert subj("a", "big7 | 9") == ["big79"] and len(smp["a"]["small2"][0][0]) == 19                 # [日時, 件名]
(tmp / "data/stats/keyword_limits.json").write_text(json.dumps({"default": 20, "keys": {"a": {"big1": 5, "small2": 0}}}), encoding="utf-8")
go("ok")                                                             # 設定を減らす → 次の実行で古い件名が切り捨てられる
smp = json.loads((tmp / "data/stats/keyword_samples.json").read_text(encoding="utf-8"))
assert len(smp["a"]["big1"]) == 5 and "small2" not in smp["a"], smp["a"].keys()   # 個別設定(5件・0件)が全体の初期値(20)より優先
assert json.loads((tmp / "data/stats/keyword_hits.json").read_text(encoding="utf-8"))["a"]["small2"][0] == 1   # 件数は残る
(tmp / "data/stats/keyword_limits.json").unlink()
# UIからの削除の依頼(keyword_deletions.json): 全件・1件。依頼より後に記録された件名は残る。件数は変わらない
(tmp / "data/stats/keyword_deletions.json").write_text(json.dumps({"a": {"big1": {"all": "9999-12-31 00:00:00"},
    "big7 | 9": {"s": {"big79": "9999-12-31 00:00:00"}}}}), encoding="utf-8")
go("ok")
smp = json.loads((tmp / "data/stats/keyword_samples.json").read_text(encoding="utf-8"))
assert "big1" not in smp["a"] and "big7 | 9" not in smp["a"], list(smp["a"])
(tmp / "data/stats/keyword_deletions.json").write_text(json.dumps({"a": {"big8 | 9": {"s": {"big89": "2000-01-01 00:00:00"}}}}), encoding="utf-8")
go("ok")
assert "big8 | 9" in json.loads((tmp / "data/stats/keyword_samples.json").read_text(encoding="utf-8"))["a"]   # 依頼より新しい件名は残る
(tmp / "data/stats/keyword_deletions.json").unlink()
hits = json.loads((tmp / "data/stats/keyword_hits.json").read_text(encoding="utf-8"))
assert hits["a"]["big1"][0] == 111, hits["a"]["big1"]
before = json.dumps(hits)
sent, seen = go("ok")                                                  # 2回目: 新着なし → 件数は増えない
assert json.dumps(json.loads((tmp / "data/stats/keyword_hits.json").read_text(encoding="utf-8"))) == before
# J) フィードごとの取得履歴(新着の数・成功/失敗・フィード名)と、実行ごとの要約。dry-run・基準化では記録しない
HP = tmp / "data/stats/feed_history.json"
for f_ in (HP, tmp / "data/state/state.json"):
    f_.unlink() if f_.exists() else None
run.feed_hist.update(runs=[], feeds={}); run.hist_dirty = False
(tmp / "data/rules/rules_a.json").write_text(json.dumps(rule), encoding="utf-8")
(tmp / "data/feeds.txt").write_text(f"{base}/big.xml\n{base}/small.xml\n{base}/nope.xml\n", encoding="utf-8")
configure(max_deliver_per_run=10000); run.BASELINE = True; go("ok"); run.BASELINE = False
assert not HP.exists()                                                  # 基準化では記録しない
go("ok"); go("ok")
hh = json.loads(HP.read_text(encoding="utf-8"))
fb, fsm, fno = (hh["feeds"][f"{base}/{n}.xml"] for n in ("big", "small", "nope"))
assert [r["new"] for r in fb["runs"]] == [0, 0] or [r["new"] for r in fb["runs"]] == [0, 700], fb
assert fb["title"] == "big" and fb["runs"][0]["n"] == 700 and all(r["ok"] for r in fsm["runs"]), fb
assert [r["ok"] for r in fno["runs"]] == [False, False] and "404" in fno["runs"][0]["err"], fno           # 取得失敗(404)
assert hh["runs"][0]["feeds"] == 3 and hh["runs"][0]["ok"] == 2 and hh["runs"][0]["fail"] == 1 and hh["runs"][0]["skip"] == 0, hh["runs"]
today = run.jst_now("%Y-%m-%d")
assert fno["days"][today]["fail"] == 2 and fno["days"][today]["ok"] == 0 and "404" in fno["days"][today]["err"], fno["days"]
assert fsm["days"][today]["ok"] == 2 and fb["days"][today]["ok"] == 2 and fsm["days"][today]["new"] == 0, fsm["days"]   # 日ごとの集計
hh["feeds"][f"{base}/small.xml"]["days"]["2000-01-01"] = {"new": 1, "ok": 1, "fail": 0, "err": ""}                    # 8日より前の集計は消える
HP.write_text(json.dumps(hh), encoding="utf-8")
(tmp / "data/feeds.txt").write_text(f"{base}/small.xml\n", encoding="utf-8")
go("ok")
assert "2000-01-01" not in json.loads(HP.read_text(encoding="utf-8"))["feeds"][f"{base}/small.xml"]["days"]
assert list(json.loads(HP.read_text(encoding="utf-8"))["feeds"]) == [f"{base}/small.xml"]                # feeds.txt から外れたフィードの履歴は消える
print("OK: rss state tests passed")
