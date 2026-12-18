"""Convert bounded inline HTML to text without rendering it or fetching resources."""

import re
from html.parser import HTMLParser

BLOCKS = {"address", "article", "blockquote", "br", "div", "footer", "h1", "h2", "h3", "h4", "hr",
          "li", "p", "section", "table", "tr"}
HIDDEN = {"head", "iframe", "noscript", "object", "script", "style", "svg", "template", "title"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
NOT_VISIBLE = re.compile(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if self.hidden or (
            tag in HIDDEN or "hidden" in attributes or attributes.get("aria-hidden") == "true"
            or NOT_VISIBLE.search(attributes.get("style") or "")
        ):
            if tag not in VOID:
                self.hidden.append(tag)
        elif tag in BLOCKS:
            self.chunks.append("\n")
        elif tag in {"td", "th"}:
            self.chunks.append(" ")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in self.hidden:
                while self.hidden.pop() != tag:
                    pass
        elif tag in BLOCKS:
            self.chunks.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(re.sub(r"\s+", " ", data))


def html_to_text(content: str) -> str:
    parser = _Text()
    parser.feed(content)
    parser.close()
    return "\n".join(line.strip() for line in "".join(parser.chunks).splitlines() if line.strip())
