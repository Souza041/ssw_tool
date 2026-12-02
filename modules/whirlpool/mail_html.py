from html import escape, unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit


class _MailHTML(HTMLParser):
    allowed = frozenset({
        "a", "b", "br", "div", "em", "hr", "i", "li", "ol", "p", "span",
        "strong", "table", "tbody", "td", "th", "tr", "u", "ul",
    })
    discard = frozenset({"script", "style", "iframe", "object", "svg", "template"})
    breaks = frozenset({"br", "div", "hr", "li", "p", "tr"})

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.html: list[str] = []
        self.text: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.discard:
            self.hidden.append(tag)
        if self.hidden or tag not in self.allowed:
            return
        href = next((value for name, value in attrs if name == "href"), None) if tag == "a" else None
        link = ""
        if href and not any(c.isspace() or ord(c) < 32 for c in href):
            try:
                parsed = urlsplit(href)
                if parsed.scheme in {"http", "https"} and parsed.hostname or parsed.scheme == "mailto" and parsed.path:
                    link = f' href="{escape(href, quote=True)}"'
            except ValueError:
                pass
        self.html.append(f"<{tag}{link}>")
        if tag in self.breaks:
            self.text.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag not in self.discard:
            self.handle_starttag(tag, attrs)
            if tag not in {"br", "hr"}:
                self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag in self.allowed and tag not in {"br", "hr"}:
            self.html.append(f"</{tag}>")
            if tag in self.breaks:
                self.text.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.html.append(escape(data, quote=False))
            self.text.append(data)

    def handle_entityref(self, name):
        self._entity(f"&{name};")

    def handle_charref(self, name):
        self._entity(f"&#{name};")

    def _entity(self, entity):
        if not self.hidden:
            self.html.append(entity)
            self.text.append(unescape(entity))


def preparar_html(value: str) -> tuple[str, str]:
    parser = _MailHTML()
    parser.feed(value)
    parser.close()
    text = "\n".join(line.strip() for line in "".join(parser.text).splitlines() if line.strip())
    return "".join(parser.html), text
