"""python tests/test_filterlib.py  (ダミーのルールだけを使うテスト。実データは不要)"""
import pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from filterlib import Msg, evaluate_chain, parse_dat
from imaputil import utf7_encode
from annotate import annotate_raw, find_link, pick_link
import email, email.header

rules = parse_dat((ROOT / "tests/fixtures/sample.dat").read_text(encoding="utf-8"))
assert len(rules) == 5 and rules[-1]["match"] == "always" and rules[-1]["result"] == "keep"
RS = [{"tag": "a", "rules": rules, "default_reject": "X_Excluded", "by_label": {"Sent": "B_ExcludedBlogs"}}]
ev = lambda **kw: evaluate_chain(RS, Msg(**kw), True)

d = ev(subject="新サービスの提供開始について")
assert d["result"] == "reject" and d["folder"] == "X_Excluded" and d["reason"] == "末尾が「について」：について", d
assert ev(subject="新作 rtx 5090 登場")["reason"] == "末尾が「について」：rtx 50"           # 大文字小文字を区別しない
assert evaluate_chain(RS, Msg(subject="rtx 5090"), False)["result"] == "keep"        # 区別する設定ならkeep
assert ev(subject="親子で学ぶ防災")["reason"] == "親子の防災：親子 | 防災" and ev(subject="親子でお出かけ")["result"] == "keep"
d = ev(subject="普通の記事", content_base="http://example-matome.blog.jp/1")
assert d["folder"] == "B_ExcludedBlogs" and d["reason"] == "除外ブログ1：example-matome.blog", d     # 移動先 Sent → B_ExcludedBlogs
assert ev(subject="質問です", from_="Sample Feed")["result"] == "reject"
assert ev(subject="質問です", from_="Other")["result"] == "keep"
assert ev(subject="今日の天気は晴れ")["result"] == "keep"
assert utf7_encode("INBOX") == "INBOX" and utf7_encode("A&B") == "A&-B"
raw = b"From: a@x\r\nSubject: =?utf-8?b?44OG44K544OI?=\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nhello"
m = email.message_from_bytes(annotate_raw(raw, "R：x | y"))
assert "【除外理由】R：x | y" in m.get_payload(decode=True).decode() and m["X-Exclusion-Reason"]
# ---- リンク帯 ----
H = lambda body: ("<html><body>" + body + "</body></html>")
assert pick_link(H('<a href="https://ex.com/top">トップ</a><a href="https://ex.com/web?id=1">ブラウザで表示</a>')) == "https://ex.com/web?id=1"
assert pick_link(H('<a href="https://ex.com/unsub">配信停止</a><a href="https://ex.com/a?x=1&amp;y=2">記事はこちら</a>')) == "https://ex.com/a?x=1&y=2"
assert pick_link(H('<a href="https://ex.com/v">View in browser</a>')) == "https://ex.com/v"
assert pick_link(H('<a href="mailto:a@b.c">連絡</a><a href="https://ex.com/unsubscribe">x</a>')) is None
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
mp = MIMEMultipart("alternative"); mp["Subject"] = "件名"; mp["From"] = "a@x"
mp.attach(MIMEText("本文", "plain", "utf-8"))
mp.attach(MIMEText(H('<a href="https://ex.com/web">ブラウザで見る</a><p>本文</p>'), "html", "utf-8"))
raw = mp.as_bytes()
assert find_link(raw) == "https://ex.com/web"
assert find_link(MIMEText("text only https://ex.com", "plain", "utf-8").as_bytes()) is None
out = email.message_from_bytes(annotate_raw(raw, None, "ニュースレター 11月号", "https://ex.com/web"))
htmls = [p for p in out.walk() if p.get_content_type() == "text/html"][0].get_payload(decode=True).decode()
assert 'class="tbband" style="display:inline-block;background:#2b3a55;color:#ffffff' in htmls and "ニュースレター 11月号" in htmls
assert "X-Exclusion-Reason" not in out and "【除外理由】" not in htmls            # 理由なし(残すメール)
out = email.message_from_bytes(annotate_raw(raw, "R：x", "件名", "https://ex.com/web"))
htmls = [p for p in out.walk() if p.get_content_type() == "text/html"][0].get_payload(decode=True).decode()
assert htmls.index("【除外理由】R：x") < htmls.index("background:#2b3a55")          # 理由 → リンク帯の順
# ---- 暗い背景 ----
import annotate
dh = annotate.dark_head
assert "@media (prefers-color-scheme: dark)" in dh("auto") and "color-scheme" in dh("auto")
assert "@media" not in dh("always") and "background-color:#000" in dh("always") and dh("off") == ""
annotate.DARK_MODE = "auto"
out = email.message_from_bytes(annotate_raw(raw))      # 理由もリンクも無い=暗い背景のCSSだけ
htmls = [p for p in out.walk() if p.get_content_type() == "text/html"][0].get_payload(decode=True).decode()
assert "prefers-color-scheme: dark" in htmls and htmls.index("<style>") < htmls.index("</head>") if "</head>" in htmls else True
src = H("<p>x</p>").replace("<html>", "<html><head><title>t</title></head>")
o = email.message_from_bytes(annotate_raw(MIMEText(src, "html", "utf-8").as_bytes()))
h2 = o.get_payload(decode=True).decode()
assert h2.index("<style>") < h2.index("</head>") and h2.index("</head>") < h2.index("<body>"), h2[:200]
annotate.DARK_MODE = "off"
o = email.message_from_bytes(annotate_raw(MIMEText(src, "html", "utf-8").as_bytes()))
assert "<style>" not in o.get_payload(decode=True).decode()
annotate.DARK_MODE = "auto"
# ---- 除外の決め手になったキーワード(件数の記録用) ----
from filterlib import hit_fragment
d = ev(subject="新作 rtx 5090 登場")
assert d["kws"] == [("a", "RTX 50")], d["kws"]                       # 件名の表記ではなく、ルール上のキーワード
assert ev(subject="親子で学ぶ防災")["kws"] == [("a", "親子"), ("a", "防災")] and ev(subject="親子で学ぶ防災")["match"] == "all"
assert ev(subject="x", content_base="http://example-matome.blog.jp/1")["kws"] == [("a", "example-matome.blog")]
assert ev(subject="新サービスの提供開始について")["kws"] == [("a", "について")]
t = {"field": "filtaquilla@mesquilla.com#subjectRegex", "op": "matches", "value": "ab|abc|zz"}
assert hit_fragment(t, Msg(subject="xabc"), False) == "ab"            # 同じ位置なら、先に書かれた語(正規表現と同じ)
assert hit_fragment(t, Msg(subject="zz abc"), False) == "zz"          # 一番左で一致する語
assert ev(subject="今日の天気は晴れ")["kws"] == []
# ---- リンク帯のリンク先から除外するサイト(blogtrottr など) ----
BT = H('<a href="https://blogtrottr.com/ad?x=1">広告</a><a href="https://www.blogtrottr.com/r/2">続き</a><a href="https://news.example/a/1">記事</a><a href="https://other.example/b">他</a>')
assert pick_link(BT) == "https://news.example/a/1"                    # blogtrottr(サブドメイン含む)を飛ばして、次のリンク
annotate.SKIP_HOSTS = []
assert pick_link(BT) == "https://blogtrottr.com/ad?x=1"                 # 設定が空なら、従来どおり最初のリンク
annotate.SKIP_HOSTS = ["blogtrottr.com"]
assert pick_link(H('<a href="https://notblogtrottr.com/x">別サイト</a>')) == "https://notblogtrottr.com/x"   # 名前が似ているだけのサイトは対象外
# ---- 件名が「...」で切れているとき、本文の完全なタイトルで補う ----
from annotate import display_title
full = "住宅ローン審査で投資用ワンルームの売却が必要になったお客さまへ　住宅営業・ローン担当者向け案内ページを公開"
pre = "ぷれりり・プレスリリース - 新着プレスリリース: "
def mail_with(body):
    m = MIMEText(H(body), "html", "utf-8"); m["Subject"] = "x"; return m.as_bytes()
raw_t = mail_with(f'<div>広告</div><h2><a href="https://news.example/1">{full}</a></h2><p>{full[:20]}の概要…</p>')
assert display_title(raw_t, pre + "住宅ローン審査で投資用ワンルームの売却が必要...") == pre + full      # "..." で切れている
assert display_title(raw_t, pre + "住宅ローン審査で投資用ワンルームの売却が必要…") == pre + full         # "…" でも
assert display_title(raw_t, pre + "完全な件名") == pre + "完全な件名"                                   # 切れていなければそのまま
assert display_title(raw_t, pre + "本文にないタイトルの先頭...") == pre + "本文にないタイトルの先頭..."      # 見つからなければそのまま
assert display_title(raw_t, "住宅ローン審査で投資用...") == full                                        # 件名の先頭からでも補える
assert "　" in display_title(raw_t, pre + "住宅ローン審査で投資用ワンルームの売却が必要...")             # 全角スペースは保つ
# 件名が「サイト名: ...」でタイトル部分が空のとき(Blogtrottr)は、帯のリンク先の記事タイトルをつなぐ
ttl = "オンライン診療プラットフォーム「Mend」、ED診療で「必要なときに飲むタイプ」を追加。提携医療機関の医師によるシルデナフィル50mgの処方に対応"
raw_b = mail_with(f'<h2>ぷれりり・プレスリリース - 新着プレスリリース</h2><a href="https://blogtrottr.com/ad"><img src="x"></a>'
                  f'<a href="https://news.example/9"><img src="y"></a><h3><a href="https://news.example/9">\n <span>{ttl[:30]}</span>{ttl[30:]}\n</a></h3>')
assert display_title(raw_b, "ぷれりり・プレスリリース - 新着プレスリリース:...", "https://news.example/9") == "ぷれりり・プレスリリース - 新着プレスリリース: " + ttl
assert display_title(raw_b, "ぷれりり・プレスリリース - 新着プレスリリース:...") == "ぷれりり・プレスリリース - 新着プレスリリース:..."   # リンク先が分からなければそのまま
assert display_title(raw_b, "完全な件名です", "https://news.example/9") == "完全な件名です"
print("OK: all tests passed")
