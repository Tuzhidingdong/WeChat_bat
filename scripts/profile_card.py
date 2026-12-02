from __future__ import annotations

import html
from html.parser import HTMLParser
from pathlib import Path
import sys

try:
    from .collections import PROFILE_CARD_CLASS
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.collections import PROFILE_CARD_CLASS


_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


class _ProfileCardParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.matches: list[str] = []
        self.active = False
        self.stack: list[str] = []
        self.buffer: list[str] = []
        self.malformed = False

    def _is_wrapper(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        values = dict(attrs)
        classes = set((values.get("class") or "").split())
        return PROFILE_CARD_CLASS in classes or tag.lower() == "mp-common-profile"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raw = self.get_starttag_text() or ""
        if not self.active:
            if not self._is_wrapper(tag, attrs):
                return
            self.active = True
            self.buffer = [raw]
            if tag.lower() not in _VOID_TAGS:
                self.stack = [tag.lower()]
            else:
                self.matches.append(raw)
                self.active = False
            return
        self.buffer.append(raw)
        if tag.lower() not in _VOID_TAGS:
            self.stack.append(tag.lower())

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raw = self.get_starttag_text() or ""
        if self.active:
            self.buffer.append(raw)
        elif self._is_wrapper(tag, attrs):
            self.matches.append(raw)

    def handle_endtag(self, tag: str) -> None:
        if not self.active:
            return
        self.buffer.append(f"</{tag}>")
        tag = tag.lower()
        if not self.stack or self.stack[-1] != tag:
            self.malformed = True
            return
        self.stack.pop()
        if not self.stack:
            self.matches.append("".join(self.buffer))
            self.buffer = []
            self.active = False

    def handle_data(self, data: str) -> None:
        if self.active:
            self.buffer.append(data)

    def handle_entityref(self, name: str) -> None:
        if self.active:
            self.buffer.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self.active:
            self.buffer.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        if self.active:
            self.buffer.append(f"<!--{data}-->")

    def handle_decl(self, decl: str) -> None:
        if self.active:
            self.buffer.append(f"<!{decl}>")


def extract_native_profile_card(body_html: str) -> str:
    """Extract exactly one original WeChat profile-card wrapper from editor HTML."""
    parser = _ProfileCardParser()
    parser.feed(body_html or "")
    parser.close()
    if parser.malformed:
        raise ValueError("Native profile-card wrapper has mismatched or unbalanced HTML tags")
    if parser.active and parser.buffer:
        # Malformed/incomplete wrapper: do not save a truncated native component.
        raise ValueError("Native profile-card wrapper is incomplete in the source draft")
    if len(parser.matches) != 1:
        raise ValueError(
            f"Expected exactly one native profile card, found {len(parser.matches)}"
        )
    result = parser.matches[0].strip()
    if PROFILE_CARD_CLASS not in result:
        raise ValueError("Extracted component does not contain the expected WeChat wrapper")
    return result
