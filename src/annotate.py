"""メールの加工: 除外理由の埋め込み と 青い帯のリンク(件名→本文中のリンク)の挿入。

- 除外理由: ヘッダー X-Exclusion-Reason、text/plain・text/html の本文先頭のバナー
- リンク帯: text/html の本文先頭に、白文字・青い帯・+3pt のリンク(RSSメッセージと同じ見た目)
添付ファイルは変更しません。
"""
import email
import email.header
import html
import re
from html.parser import HTMLParser
from urllib.parse import urlparse

LINK_STYLE = ("display:inline-block;background:#2b3a55;color:#ffffff;text-decoration:none;"
              "font-size:1.3em;font-size:calc(1em + 3pt);padding:4px 10px;border-radius:4px")
REASON_STYLE = ("background:#fff3cd;border:1px solid #e0c36a;padding:6px 10px;"
                "margin:0 0 12px;font:13px sans-serif;color:#5c4a00")

BROWSER_RE = re.compile(r"ブラウザ|ウェブ版|web版|webで|view\s+(this\s+)?(email|e-mail|message|mail)?\s*(in|on)?\s*(your\s+)?(web\s+)?browser"
                        r"|view\s+online|view\s+in\s+browser|online\s+version|read\s+online|表示されない", re.I)
SKIP_RE = re.compile(r"配信停止|配信解除|購読解除|解除|unsubscribe|opt[- ]?out|email\s*preferences|メール配信設定", re.I)


SKIP_HOSTS = ["blogtrottr.com"]  # リンク帯のリンク先にしないサイト(広告など)。サブドメインも対象。config.json の mail.skip_link_hosts で変更
DARK_MODE = "auto"  # auto: ダークモードの時だけ暗くする / always: 常に暗くする / off: 何もしない

_DARK_RULES = (
    "html,body,table,thead,tbody,tfoot,tr,td,th,div,section,article,header,footer,center,p,span,li,ul,ol,"
    "h1,h2,h3,h4,h5,h6,blockquote,pre,code,font,strong,em,b,i,u,small"
    "{background-color:#000 !important;color:#e8e8e8 !important}"
    "a{color:#8ab4f8 !important}img{background-color:transparent !important}"
    ".tbreason{background-color:#3a3320 !important;color:#f3e3a0 !important;border-color:#8a7a3a !important}"
    "a.tbband,a.tbband *{color:#ffffff !important}a.tbband{background-color:#2b3a55 !important}"
    "a.tbband *{background-color:transparent !important}"
)


def dark_head(mode=None) -> str:
    """HTMLメールを暗い背景にするための <meta>/<style>。Macの「メッセージの背景を暗くする」でも
    本文が白のままになる(明るい背景を指定したHTMLメール)のを防ぐ。"""
    mode = mode or DARK_MODE
    if mode == "off":
        return ""
    css = _DARK_RULES if mode == "always" else "@media (prefers-color-scheme: dark){" + _DARK_RULES + "}"
    return ('<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
            "<style>:root{color-scheme:light dark}" + css + "</style>")


def _inject_head(t: str, head: str) -> str:
    for pat in (r"(</head\s*>)", r"(<head[^>]*>)", r"(<html[^>]*>)"):
        new, n = re.subn(pat, lambda m: (head + m.group(1)) if "/" in m.group(1)[:3] else (m.group(1) + head), t, count=1, flags=re.I)
        if n:
            return new
    return head + t


def has_html(raw: bytes) -> bool:
    msg = email.message_from_bytes(raw)
    return any(p.get_content_type() == "text/html" and p.get_content_disposition() != "attachment" for p in msg.walk())


def banner(reason: str) -> str:
    return f"【除外理由】{reason}"


def _decode(part):
    payload = part.get_payload(decode=True) or b""
    cs = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(cs, "replace")
    except LookupError:
        return payload.decode("utf-8", "replace")


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self._href, self._text = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._text = dict(attrs).get("href"), []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href.strip(), re.sub(r"[ \t\r\n]+", " ", "".join(self._text)).strip()))
            self._href = None


class _Texts(HTMLParser):
    """本文のテキストを、タグごとのまとまり(見出し・リンク文字・段落など)に分けて集める。"""

    def __init__(self):
        super().__init__()
        self.nodes, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        t = re.sub(r"[ \t\r\n]+", " ", data).strip()   # 全角スペースは残す
        if t and not self._skip:
            self.nodes.append(t)


def anchor_text(html_text: str, url: str) -> str:
    """指定したURLへのリンクの文字(同じURLのリンクが複数あれば、一番長いもの)。"""
    p = _Anchors()
    try:
        p.feed(html_text)
    except Exception:
        pass
    texts = [t for h, t in p.links if h == url and t]
    return max(texts, key=len) if texts else ""


def display_title(raw: bytes, subject: str, url=None) -> str:
    """帯に表示する件名。件名が「...」「…」で途中までしかないとき(例: Blogtrottr)は、本文中の完全なタイトルで補う。
    切れた件名の末尾の一部で始まる本文テキストを探し、その手前までを残して、本文のテキストにつなぐ。"""
    m = re.search(r"(?:\.{3}|…)\s*$", subject or "")
    if not m:
        return subject
    t = subject[:m.start()].rstrip()
    p, msg = _Texts(), email.message_from_bytes(raw)
    for part in msg.walk():
        if part.get_content_type() == "text/html" and part.get_content_disposition() != "attachment":
            try:
                p.feed(_decode(part))
            except Exception:
                pass
    for i in range(len(t)):                       # 長い接頭辞から順に試す
        s = t[i:]
        if i > 0 and len(s) < 8:                  # 短すぎる一致は偶然の可能性が高い
            break
        for n in p.nodes:
            if len(s) < len(n) <= 300 and n.startswith(s):
                return t[:i] + n
    # 件名が「サイト名: ...」のようにタイトル部分が空で切れているとき(例: 「…新着プレスリリース:...」)は、
    # 帯のリンク先の記事タイトル(そのリンクの文字)を、件名の後ろにつなぐ
    if url and re.search(r"[:：]$", t):
        for part in msg.walk():
            if part.get_content_type() == "text/html" and part.get_content_disposition() != "attachment":
                a = anchor_text(_decode(part), url)
                if 4 <= len(a) <= 300:
                    return t + " " + a
    return subject


def pick_link(html_text: str):
    """「ブラウザで見る」系のリンク → 無ければ、配信停止などを除いた最初のリンク。"""
    p = _Anchors()
    try:
        p.feed(html_text)
    except Exception:
        pass
    def skipped(href):
        host = (urlparse(href).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in SKIP_HOSTS)

    cands = [(h, t) for h, t in p.links
             if re.match(r"https?://", h, re.I) and not SKIP_RE.search(t + " " + h) and not skipped(h)]
    for h, t in cands:
        if BROWSER_RE.search(t):
            return h
    return cands[0][0] if cands else None


def find_link(raw: bytes):
    msg = email.message_from_bytes(raw)
    for part in msg.walk():
        if part.get_content_type() == "text/html" and part.get_content_disposition() != "attachment":
            url = pick_link(_decode(part))
            if url:
                return url
    return None


def annotate_raw(raw: bytes, reason=None, subject=None, url=None) -> bytes:
    """reason があれば除外理由を、subject と url があれば青い帯のリンクを埋め込む。"""
    msg = email.message_from_bytes(raw)
    if reason:
        del msg["X-Exclusion-Reason"]
        msg["X-Exclusion-Reason"] = email.header.Header(reason, "utf-8")
    html_pre = ""
    if reason:
        html_pre += f'<div class="tbreason" style="{REASON_STYLE}">{html.escape(banner(reason))}</div>'
    if subject and url:
        html_pre += (f'<p><a href="{html.escape(url)}" class="tbband" style="{LINK_STYLE}">'
                     f'<font color="#ffffff">{html.escape(subject or "(無題)")}</font></a></p>')
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ct = part.get_content_type()
        if ct == "text/plain" and reason:
            new = f"{banner(reason)}\n{'-' * 30}\n\n{_decode(part)}"
        elif ct == "text/html" and (html_pre or dark_head()):
            t = _decode(part)
            new, n = re.subn(r"(<body[^>]*>)", lambda m: m.group(1) + html_pre, t, count=1, flags=re.I)
            if not n:
                new = html_pre + t
            if dark_head():
                new = _inject_head(new, dark_head())
        else:
            continue
        del part["Content-Transfer-Encoding"]
        part.set_payload(new, "utf-8")
    return msg.as_bytes()
