"""メール処理(件名が切れたメールの判定を、補ったタイトルで行う)のテスト。python tests/test_mail_flow.py"""
import email, email.header, json, os, sys, tempfile
from pathlib import Path
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
tmp = Path(tempfile.mkdtemp()); (tmp / "rules").mkdir(); (tmp / "state").mkdir()
os.environ.update(DATA_DIR=str(tmp), QUIET_LOG="1"); os.environ.pop("DRY_RUN", None)
import imaputil, run  # noqa: E402

RX = "filtaquilla@mesquilla.com#subjectRegex"
rules = [{"name": "ED", "enabled": True, "match": "any", "terms": [{"field": RX, "op": "matches", "value": "ED診療|育毛"}],
          "result": "reject", "label": "興味なし（単語）"},
         {"name": "移動", "enabled": True, "match": "always", "terms": [], "result": "keep", "label": "INBOX"}]
(tmp / "rules/rules_a.json").write_text(json.dumps(rules), encoding="utf-8")
cfg = {"regex_ignore_case": True, "processed_folder": "N_P", "account": {},
       "rulesets": {"a": {"file": "rules/rules_a.json", "default_reject": "X"}}, "mail": {"rulesets": ["a"]}}


def mk(subject, title, link="https://news.example/1"):
    html = (f'<html><body><a href="https://blogtrottr.com/ad"><img src="x"></a>'
            f'<h2><a href="{link}">{title}</a></h2></body></html>')
    m = MIMEMultipart("alternative"); m.attach(MIMEText("t", "plain", "utf-8")); m.attach(MIMEText(html, "html", "utf-8"))
    m["Subject"] = email.header.Header(subject, "utf-8"); m["From"] = "news@blogtrottr.com"
    return m.as_bytes()


class IM:
    def __init__(self, msgs): self.f = {"INBOX": dict(msgs)}; self.app = []; self.ops = []
    def list(self): return ("OK", [b'(\\HasNoChildren) "." "N_P"', b'(\\HasNoChildren) "." "X"'])
    def create(self, *a): return ("OK", [])
    def subscribe(self, *a): return ("OK", [])
    def noop(self): return ("OK", [])
    def select(self, *a, **k): return ("OK", [b"1"])
    def uid(self, cmd, *a):
        if cmd == "SEARCH": return ("OK", [b" ".join(str(i).encode() for i in self.f["INBOX"])])
        if cmd == "FETCH": return ("OK", [(f"{a[0]} (FLAGS () INTERNALDATE \"01-Dec-2026 10:00:00 +0900\" BODY[] {{1}}".encode(), self.f["INBOX"][int(a[0])]), b")"])
        if cmd == "COPY": self.ops.append(("COPY", a[0])); return ("OK", [])
        if cmd == "STORE": return ("OK", [])
    def append(self, folder, flags, date, data): self.app.append((folder.strip('"'), data)); return ("OK", [])
    def expunge(self): return ("OK", [])


pre = "ぷれりり・プレスリリース - 新着プレスリリース:"
T1 = "オンライン診療プラットフォーム「Mend」、ED診療で「必要なときに飲むタイプ」を追加"   # 件名が切れていて、タイトルにだけ「ED診療」がある
T2 = "新しい工場を稼働開始"
im = IM({1: mk(pre + "...", T1), 2: mk(pre + "...", T2, "https://news.example/2"), 3: mk("普通の件名", "別のタイトル")})
class S:
    def ensure(self): return imaputil.Mailbox(im, dry=False)
run.load_stats()
run.run_mail(cfg, S())
dest = [(f, email.message_from_bytes(d)) for f, d in im.app]
assert dest[0][0] == "X" and "ED診療" in str(email.header.make_header(email.header.decode_header(dest[0][1]["X-Exclusion-Reason"]))), dest[0][0]
assert run.stats_samples["a"]["ED診療"][0][1] == pre + " " + T1, run.stats_samples          # 保管する件名も、補ったタイトル
assert [f for f, _ in dest] == ["X", "N_P", "N_P"], [f for f, _ in dest]                    # 2通目・3通目は残る(補ったタイトルにも該当語なし)
h2 = [p for p in dest[1][1].walk() if p.get_content_type() == "text/html"][0].get_payload(decode=True).decode()
assert pre + " " + T2 in h2                                                                   # 帯の文字は補ったタイトル
print("OK: mail flow tests passed")
