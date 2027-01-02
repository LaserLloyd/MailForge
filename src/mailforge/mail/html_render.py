"""Untrusted mail HTML: text extraction, previews and a sandboxed display copy.

Two outputs, never mixed up:

* :func:`extract_text` turns a mail's HTML into readable text for the Plain
  text view, every preview and snippet, search and any model excerpt. Layout
  tables (the nested grids marketing mail is built from) are flattened to
  their text in reading order; only genuine DATA tables (an order summary:
  few columns, mostly short text, a header or numbers) stay tables. Hidden
  preheader padding, tracking pixels, zero-width characters, ``|`` / ``---``
  scaffolding and "view in browser" boilerplate are removed.
* :func:`display_document` builds the Formatted view: the mail's own HTML,
  cleaned with a strict allowlist, wrapped in a document with its own
  Content-Security-Policy. The UI shows it in an ``<iframe sandbox srcdoc>``
  WITHOUT ``allow-scripts`` and WITHOUT ``allow-same-origin``, so a mail can
  neither run code nor reach the app's cookies or DOM, and the CSP blocks
  every network fetch except images the person chose to load.

:func:`preview` is the one-line summary under a subject: the first meaningful
sentence of the extracted text.
"""

from __future__ import annotations

import re
from html import escape
from urllib.parse import urlsplit

import lxml.html
from lxml import etree
from lxml_html_clean import Cleaner

from .normalize import replace_md_links

# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
#: Characters used as invisible padding in preheaders, or that carry nothing.
_INVISIBLE = re.compile(
    "[­͏؜ᅟᅠ឴឵᠎​-‏‪-‮"
    "⁠-⁤⁦-⁯ㅤ﻿ﾠ\U000e0000-\U000e007f]"
)
#: Spaces of every width become one plain space.
_SPACES = re.compile("[ \t  -   　]+")
#: A line that is only table/rule scaffolding.
_SCAFFOLD_LINE = re.compile(r"^[\s|:\-_=*~.·•]*$")
#: Lines that are boilerplate in every newsletter.
_BOILERPLATE = re.compile(
    r"(?i)^\W*(?:view\s+(?:this\s+(?:e-?mail|message)\s+)?(?:in|on)\s+(?:your\s+|a\s+)?(?:web\s*)?browser"
    r"|view\s+(?:it\s+)?online|view\s+as\s+(?:a\s+)?web\s*page|web\s*version"
    r"|having\s+trouble\s+(?:viewing|reading)(?:\s+this)?(?:\s+e-?mail)?"
    r"|can'?t\s+see\s+(?:this|the\s+images)"
    r"|(?:ブラウザ|ウェブ|web)(?:で|版で)?(?:表示|見る|閲覧)(?:する)?"
    r"|メールが正しく表示されない(?:場合)?(?:は)?.*"
    r")\W*$"
)
_LINK_TOKEN = re.compile(r"\[link_\d+\]")
_BARE_URL = re.compile(r"(?:https?://|mailto:)\S+")

_BLOCK_TAGS = frozenset(
    {
        "address", "article", "aside", "blockquote", "center", "dd", "div", "dl", "dt",
        "fieldset", "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
        "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "tbody",
        "td", "tfoot", "th", "thead", "tr", "ul", "caption",
    }
)
_DROP_TAGS = frozenset(
    {
        "script", "style", "head", "title", "meta", "link", "noscript", "template", "svg",
        "math", "iframe", "frame", "frameset", "object", "embed", "applet", "audio", "video",
        "canvas", "input", "button", "select", "textarea", "option", "map", "area", "base",
    }
)
_HIDDEN_STYLE = re.compile(
    r"(?i)(?:display\s*:\s*none|visibility\s*:\s*hidden|mso-hide\s*:\s*all"
    r"|max-height\s*:\s*0(?:px)?\s*(?:[;!]|$)"
    r"|opacity\s*:\s*0(?:\.0+)?\s*(?:[;!]|$)|(?<![-\w])height\s*:\s*0(?:px)?\s*(?:[;!]|$)"
    r"|(?<![-\w])width\s*:\s*0(?:px)?\s*(?:[;!]|$))"
)
# Most newsletter and receipt builders put font-size:0 on every wrapper and the real size on the text
# inside. So a zero size does not hide the element: it hides the text that inherits it.
_FONT = re.compile(r"(?i)(?<![-\w])font(?:-size)?\s*:([^;]*)")
_SIZE = re.compile(r"(?i)(?<![\w.#])(\d+(?:\.\d+)?|\.\d+)(px|pt|pc|rem|em|%|mm|cm|in|vw|vh)?(?![\w.])")
_SIZE_WORD = re.compile(r"(?i)\b(?:small|medium|large)\b")
_CLICKABLE = ("http://", "https://", "mailto:")


#: HTML beyond this is not parsed (a mail that large is not one to read here).
MAX_HTML_CHARS = 5_000_000


def _unlink(text: str) -> str:
    """Markdown links reduced to their text."""
    return replace_md_links(text, lambda label, _url: label)


def clean_inline(text: str) -> str:
    """Drop invisible padding characters and fold every kind of space."""
    return _SPACES.sub(" ", _INVISIBLE.sub("", text or ""))


def _parse(html: str):
    if isinstance(html, bytes):
        html = html.decode("utf-8", errors="replace")
    html = str(html or "")[:MAX_HTML_CHARS]
    if not html.strip():
        return None
    try:
        parser = lxml.html.HTMLParser()
        doc = lxml.html.document_fromstring(html, parser=parser)
        last = parser.error_log.last_error
        if last is not None and "depth" in (last.message or "").lower():
            # libxml2 stops at 256 nested elements and drops everything after:
            # the mail would look empty. Show its text instead.
            return _text_only(html)
        return doc
    except (etree.ParserError, ValueError):
        try:
            return lxml.html.fragment_fromstring(html, create_parent="div")
        except (etree.ParserError, ValueError):
            return None


class _TextTarget:
    """lxml parser target that keeps the text and builds no tree, so nesting
    depth costs nothing."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.dropping: str | None = None

    def start(self, tag: str, _attrs) -> None:
        if self.dropping is None and tag in ("script", "style", "title"):
            self.dropping = tag
        elif tag in _BLOCK_TAGS or tag == "br":
            self.parts.append("\n")

    def end(self, tag: str) -> None:
        if tag == self.dropping:
            self.dropping = None

    def data(self, text: str) -> None:
        if self.dropping is None:
            self.parts.append(text)

    def close(self) -> str:
        return "".join(self.parts)


def _text_only(html: str):
    """A flat ``<pre>`` document holding the text of too deeply nested HTML."""
    text = etree.fromstring(html, etree.HTMLParser(target=_TextTarget(), huge_tree=True))
    doc = lxml.html.Element("div")
    etree.SubElement(doc, "pre").text = tidy_text(text)
    return doc


def _is_hidden(el) -> bool:
    if el.get("hidden") is not None:
        return True
    if (el.get("aria-hidden") or "").lower() == "true" and not (el.text_content() or "").strip():
        return True
    style = el.get("style") or ""
    return bool(style and _HIDDEN_STYLE.search(style))


def _zero_font(el, inherited: bool) -> bool:
    """Is this element's own text at size zero? ``inherited``: its parent's is."""
    fonts = _FONT.findall(el.get("style") or "")
    if not fonts:
        return inherited
    for number, unit in _SIZE.findall(fonts[-1]):
        if float(number) == 0:
            return True
        if unit.lower() in ("em", "%"):  # a share of the parent's size
            return inherited
        if unit:
            return False
    return inherited and not _SIZE_WORD.search(fonts[-1])


def _tag(el) -> str:
    tag = el.tag
    return tag.lower() if isinstance(tag, str) else ""


# --------------------------------------------------------------------------- #
# Data table or layout table?
# --------------------------------------------------------------------------- #
_NUMERIC = re.compile(r"(?:[¥$€£₩]|円|JPY|USD|EUR)?\s*-?\d[\d,.\s]*(?:円|%|JPY|USD|EUR)?")


def _rows(table) -> list:
    """The table's own rows (not rows of tables nested inside it)."""
    out = []
    for tr in table.iter("tr"):
        parent = tr.getparent()
        while parent is not None and _tag(parent) != "table":
            parent = parent.getparent()
        if parent is table:
            out.append(tr)
    return out


def _cells(tr) -> list:
    return [c for c in tr if _tag(c) in ("td", "th")]


def _cell_text(cell) -> str:
    return " ".join(clean_inline(cell.text_content() or "").split())


def is_data_table(table) -> bool:
    """True for a table that carries data (an order summary, a statement), False
    for a layout grid. Rules, all of which must hold:

    * no table nested inside it (layout grids nest; data tables do not);
    * at least 2 rows and at least 4 cells, 2 to 8 columns in the typical row,
      and most rows (75%) have that same number of cells;
    * text in at least 60% of the cells, averaging at most 60 characters;
    * a header (``<th>`` cells or a ``<thead>``), or a column where most cells
      are numbers or money.
    """
    if any(True for _ in table.iterdescendants("table")):
        return False
    rows = [r for r in _rows(table) if not _is_hidden(r)]
    if len(rows) < 2:
        return False
    widths = [len(_cells(r)) for r in rows]
    common = max(set(widths), key=widths.count)
    if not 2 <= common <= 8 or widths.count(common) < 0.75 * len(rows):
        return False
    texts = [[_cell_text(c) for c in _cells(r)] for r in rows]
    flat = [t for row in texts for t in row]
    if len(flat) < 4:
        return False
    filled = [t for t in flat if t]
    if len(filled) < 0.6 * len(flat):
        return False
    if sum(len(t) for t in filled) / max(1, len(filled)) > 60:
        return False
    has_header = any(True for _ in table.iter("th")) or any(True for _ in table.iter("thead"))
    if has_header:
        return True
    for col in range(common):
        column = [row[col] for row in texts if len(row) == common and row[col]]
        numeric = [t for t in column if _NUMERIC.fullmatch(t.strip())]
        if len(column) >= 2 and len(numeric) >= 0.5 * len(column):
            return True
    return False


# --------------------------------------------------------------------------- #
# Text extraction
# --------------------------------------------------------------------------- #
class _Text:
    """Accumulates inline text into blocks separated by line breaks."""

    def __init__(self) -> None:
        self.parts: list[str] = []

    def inline(self, text: str) -> None:
        if text:
            self.parts.append(clean_inline(text))

    def br(self) -> None:
        self.parts.append("\n")

    def block(self) -> None:
        self.parts.append("\n\n")

    def raw_block(self, text: str) -> None:
        self.parts.append("\n\n" + text + "\n\n")

    def result(self) -> str:
        return "".join(self.parts)


def _link_text(el, href: str, inner: str) -> str:
    inner = " ".join(inner.split())
    if not href.lower().startswith(_CLICKABLE):
        return inner
    if not inner:
        return ""
    if inner == href or inner.rstrip("/") == href.rstrip("/"):
        return href
    return f"[{inner.replace('[', '(').replace(']', ')')}]({href})"


def _inline_text(el, zero: bool = False) -> str:
    """Flattened text of an element, links kept as Markdown links."""
    out = _Text()
    _walk(el, out, inline_only=True, zero=zero)
    return " ".join(out.result().split())


def _table_markdown(table, zero: bool = False) -> str:
    rows = [r for r in _rows(table) if not _is_hidden(r)]
    grid = [[_inline_text(c, _zero_font(r, zero)).replace("|", "/") for c in _cells(r)] for r in rows]
    width = max(len(r) for r in grid)
    grid = [r + [""] * (width - len(r)) for r in grid]
    lines = ["| " + " | ".join(grid[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in grid[1:]]
    return "\n".join(lines)


def _walk(el, out: _Text, inline_only: bool = False, zero: bool = False) -> None:
    """``zero``: the text around ``el`` is at font size zero, so nobody sees it."""
    tail = el.tail if not zero else " " if el.tail else ""
    tag = _tag(el)
    if not tag:  # comment / processing instruction
        if tail:
            out.inline(tail)
        return
    if tag in _DROP_TAGS or _is_hidden(el):
        if tail:
            out.inline(tail)
        return
    if tag == "img":
        if tail:
            out.inline(tail)
        return
    if tag == "br":
        out.br() if not inline_only else out.inline(" ")
        if tail:
            out.inline(tail)
        return
    zero = _zero_font(el, zero)
    if tag == "a":
        href = (el.get("href") or "").strip()
        out.inline(_link_text(el, href, _inline_text_children(el, zero)))
        if tail:
            out.inline(tail)
        return
    if tag == "table" and not inline_only and is_data_table(el):
        out.raw_block(_table_markdown(el, zero))
        if tail:
            out.inline(tail)
        return
    is_block = tag in _BLOCK_TAGS and not inline_only
    if is_block:
        out.block()
        if tag == "li" and not zero:
            out.inline("* ")
        if tag == "hr":
            out.block()
    if el.text and not zero:
        out.inline(el.text)
    for child in el:
        _walk(child, out, inline_only, zero)
    if is_block:
        out.block()
    elif inline_only and tag in _BLOCK_TAGS:
        out.inline(" ")
    if tail:
        out.inline(tail)


def _inline_text_children(el, zero: bool = False) -> str:
    out = _Text()
    if el.text and not zero:
        out.inline(el.text)
    for child in el:
        _walk(child, out, inline_only=True, zero=zero)
    return out.result()


def tidy_text(text: str) -> str:
    """Clean extracted or plain text: invisible padding, scaffolding lines,
    boilerplate, runs of spaces and blank lines."""
    lines: list[str] = []
    blank = 0
    for raw in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = clean_inline(raw).strip()
        if line.startswith("|") and line.endswith("|") and not _SCAFFOLD_LINE.match(line):
            # A data-table line: keep it whole.
            pass
        elif _SCAFFOLD_LINE.match(line):
            prev = lines[-1] if lines else ""
            # Keep the header separator right under a data-table header line.
            if not (line.startswith("|") and "-" in line and prev.startswith("|")
                    and not _SCAFFOLD_LINE.match(prev)):
                line = ""
        elif _BOILERPLATE.match(_unlink(line)):
            line = ""
        if not line:
            blank += 1
            if blank == 1 and lines:
                lines.append("")
            continue
        blank = 0
        lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def extract_text(html: str | bytes | None) -> str:
    """Readable text of a mail's HTML (see the module docstring)."""
    doc = _parse(html or "")
    if doc is None:
        return ""
    body = doc.find("body") if _tag(doc) == "html" else doc
    out = _Text()
    _walk(body if body is not None else doc, out)
    return tidy_text(out.result())


# --------------------------------------------------------------------------- #
# Previews
# --------------------------------------------------------------------------- #
def preview(text: str | None, n: int = 140) -> str:
    """The first meaningful sentence(s) of a body, on one line.

    Works on new extractions and on text stored by older versions (which may
    hold whole Markdown layout tables): table lines, scaffolding, bare URLs,
    link tokens and boilerplate are skipped; a data-table line is used only
    when nothing else is left.
    """
    picked: list[str] = []
    table_lines: list[str] = []
    for raw in tidy_text(text or "").split("\n"):
        line = _unlink(raw)
        line = _LINK_TOKEN.sub("", line)
        line = _BARE_URL.sub("", line)
        if line.count("|") >= 2:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            cells = [c for c in cells if c and not _SCAFFOLD_LINE.match(c)]
            if cells:
                table_lines.append(" · ".join(cells))
            continue
        line = line.lstrip("*#> ").strip()
        line = " ".join(line.split())
        if len(re.sub(r"\W", "", line)) < 2 or _BOILERPLATE.match(line):
            continue
        picked.append(line)
        if sum(len(p) for p in picked) >= n:
            break
    if not picked:
        picked = table_lines[:3]
    s = " ".join(picked)
    return s[:n].rstrip() + ("…" if len(s) > n else "")


# --------------------------------------------------------------------------- #
# Sanitised display copy
# --------------------------------------------------------------------------- #
_SAFE_ATTRS = frozenset(
    {
        "align", "alt", "bgcolor", "border", "cellpadding", "cellspacing", "class", "color",
        "colspan", "dir", "face", "height", "href", "lang", "rowspan", "size", "src", "style",
        "summary", "title", "valign", "width", "start", "type", "abbr", "scope", "headers",
        "nowrap", "background",
    }
)
_DISPLAY_CLEANER = Cleaner(
    scripts=True,
    javascript=True,
    comments=True,
    style=False,  # <style> blocks are kept but scrubbed below (no url/import)
    inline_style=False,
    links=True,
    meta=True,
    page_structure=True,
    processing_instructions=True,
    embedded=True,
    frames=True,
    forms=True,
    annoying_tags=True,
    remove_unknown_tags=True,
    safe_attrs_only=True,
    safe_attrs=_SAFE_ATTRS,
    kill_tags=("script", "noscript", "template", "svg", "math", "object", "embed", "applet",
               "iframe", "frame", "frameset", "audio", "video", "canvas", "base"),
)
#: Anything in CSS that can fetch, run code or escape the frame.
_CSS_DANGER = re.compile(
    r"(?is)@import[^;]*;?|@font-face\s*\{[^}]*\}?|url\s*\([^)]*\)?|image-set\s*\(|"
    r"expression\s*\(|behavior\s*:|-moz-binding\s*:|javascript\s*:|vbscript\s*:|"
    r"position\s*:\s*fixed"
)
#: ``<`` that could open or close a tag. A ``<style>`` element's text is written
#: out unescaped, so one left here would end it and start live markup.
_CSS_TAG = re.compile(r"<(?![\s=])")
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", re.S)
_TRACKER_DIM = re.compile(r"(?i)(?:^|[;\s])(?:width|height)\s*:\s*[01](?:px)?\b")


def _css_unescape(m: re.Match[str]) -> str:
    code = int(m.group(1), 16) if m.group(1) else 0
    return m.group(2) or (chr(code) if 0 < code < 0x110000 else "")


def scrub_css(css: str) -> str:
    css = css or ""
    for _ in range(5):
        # Removing one match can join the text around it into another.
        out = _CSS_DANGER.sub("", css)
        if out == css:
            break
        css = out
    else:
        return ""
    plain = _CSS_ESCAPE.sub(_css_unescape, css) if "\\" in css else css
    if "/*" in plain:
        plain = re.sub(r"/\*.*?(?:\*/|$)", "", plain, flags=re.S)
    if plain is not css and _CSS_DANGER.search(plain):
        return ""  # hidden behind an escape or a comment: none of it is wanted
    return _CSS_TAG.sub("", css)


def _is_tracker(img) -> bool:
    for attr in ("width", "height"):
        value = (img.get(attr) or "").strip().lower().removesuffix("px")
        if value in {"0", "1", "2"}:
            return True
    return bool(_TRACKER_DIM.search(img.get("style") or ""))


def _host(url: str) -> str:
    try:
        # A browser reads "\\" as "/", so "https://evil\\@good/" goes to evil.
        return (urlsplit(url.replace("\\", "/")).hostname or "").lower()
    except ValueError:
        return ""


def sanitize_display_html(
    html: str | bytes | None, *, allow_images: bool = False, show_links: bool = False,
    with_links: bool = False,
):
    """Strict-allowlist copy of a mail's HTML body for the sandboxed frame.

    Returns ``(body_html, blocked_images)``; with ``with_links=True`` also
    ``[(href, visible_text), ...]`` for each clickable anchor kept, in order. Rules:

    * scripts, event handlers, ``javascript:``/``data:`` (non-image) URLs,
      forms and their controls, frames, objects, media, ``<base>``, ``<meta>``,
      ``<link>`` and unknown tags are removed; only layout/text attributes stay;
    * CSS (inline and ``<style>``) keeps its looks but loses ``url()``,
      ``@import``, ``@font-face``, ``expression()``, bindings and ``position:
      fixed``;
    * tracking pixels (0-2 px images) are always removed; other remote images
      are removed unless ``allow_images`` (then only ``https`` ones load);
      ``data:image`` pictures (no network) are kept except SVG; ``cid:`` parts
      are not resolved;
    * links: only ``http(s)``/``mailto`` survive. With ``show_links=False``
      they are inert text; with ``show_links=True`` they open in a new tab with
      ``rel="noopener noreferrer nofollow"`` and the real destination is shown
      in the title and as a host label after the text.
    """
    doc = _parse(html or "")
    if doc is None:
        return ("", 0, []) if with_links else ("", 0)
    try:
        cleaned = _DISPLAY_CLEANER.clean_html(doc)
    except Exception:  # noqa: BLE001 — never show uncleaned markup
        fallback = ("<pre>" + escape(extract_text(html)) + "</pre>", 0)
        return (*fallback, []) if with_links else fallback
    blocked = 0
    kept_links: list[tuple[str, str]] = []
    for el in list(cleaned.iter()):
        tag = _tag(el)
        if not tag:
            continue
        if tag == "style":
            el.text = scrub_css(el.text or "")
            for child in list(el):
                el.remove(child)
            continue
        style = el.get("style")
        if style is not None:
            el.set("style", scrub_css(style))
        if el.get("background") is not None:
            del el.attrib["background"]
        # <area>, <source> and friends: only a link and a picture, both checked
        # below, may point anywhere.
        if tag != "a":
            el.attrib.pop("href", None)
        if tag != "img":
            el.attrib.pop("src", None)
        if tag == "img":
            src = (el.get("src") or "").strip()
            low = src.lower()
            if _is_tracker(el) or not src:
                el.drop_tree()
                continue
            if low.startswith("data:image/") and not low.startswith("data:image/svg"):
                continue
            if allow_images and low.startswith("https://"):
                el.set("referrerpolicy", "no-referrer")
                el.set("loading", "lazy")
                continue
            blocked += 1
            alt = (el.get("alt") or "").strip()
            el.attrib.pop("src", None)
            if alt:
                span = etree.Element("span")
                span.set("class", "mf-img-alt")
                span.text = f"[{alt[:80]}]"
                span.tail = el.tail
                el.getparent().replace(el, span)
            else:
                el.drop_tree()
            continue
        if tag == "a":
            href = (el.get("href") or "").strip()
            if with_links and href.lower().startswith(_CLICKABLE):
                kept_links.append((href, clean_inline(el.text_content() or "").strip()))
            for attr in ("target", "rel", "href"):
                el.attrib.pop(attr, None)
            if show_links and href.lower().startswith(_CLICKABLE):
                el.set("href", href)
                el.set("target", "_blank")
                el.set("rel", "noopener noreferrer nofollow")
                el.set("referrerpolicy", "no-referrer")
                el.set("title", href[:500])
                host = _host(href) if not href.lower().startswith("mailto:") else "email"
                if host:
                    parent = el.getparent()
                    if parent is not None:
                        label = etree.Element("span")
                        label.set("class", "mf-dest")
                        # Inline and important: the mail's own CSS cannot hide it.
                        label.set("style", _DEST_STYLE)
                        label.text = f" ({host})"
                        label.tail = el.tail
                        el.tail = None
                        parent.insert(parent.index(el) + 1, label)
            else:
                el.set("class", ((el.get("class") or "") + " mf-inert").strip())
                if href:
                    el.set("title", "Links are off. Use Show links above to see where it goes.")
    body = cleaned.find(".//body") if _tag(cleaned) == "html" else None
    root = body if body is not None else cleaned
    inner = (root.text and escape(root.text)) or ""
    inner += "".join(
        etree.tostring(child, method="html", encoding="unicode") for child in root
    )
    if with_links:
        return inner, blocked, kept_links
    return inner, blocked


_DEST_STYLE = (
    "display:inline!important;visibility:visible!important;opacity:1!important;"
    "position:static!important;font-size:11px!important;color:#6b6b70!important;"
    "background:#fff!important;text-indent:0!important;letter-spacing:normal!important"
)


#: The frame's own policy: nothing may load or run except inline styles and,
#: when allowed, https images. ``form-action``/``base-uri`` close the rest.
def frame_csp(allow_images: bool) -> str:
    img = "data: https:" if allow_images else "data:"
    return (
        "default-src 'none'; style-src 'unsafe-inline'; "
        f"img-src {img}; font-src 'none'; form-action 'none'; base-uri 'none'; "
        "frame-src 'none'; connect-src 'none'; media-src 'none'; object-src 'none'"
    )


#: Mail is shown on light paper whatever the app theme: senders design for a
#: white background, and dark-mode inversion breaks their colours and logos.
_FRAME_STYLE = (
    "html{background:#fff;color:#1d1d1f;color-scheme:light}"
    "body{margin:14px;font:14px/1.5 -apple-system,'Segoe UI',Roboto,'Noto Sans JP',"
    "'Hiragino Sans',sans-serif;overflow-wrap:anywhere;word-break:normal}"
    "img{max-width:100%;height:auto}"
    "table{max-width:100%!important}"
    "td,th{word-break:normal}"
    "a.mf-inert{color:inherit;text-decoration:underline dotted;cursor:default}"
    ".mf-dest{font-size:11px;color:#6b6b70;text-decoration:none}"
    ".mf-img-alt{color:#6b6b70;font-size:12px}"
    "pre{white-space:pre-wrap}"
)


def display_document(
    html: str | bytes | None, *, allow_images: bool = False, show_links: bool = False,
    with_links: bool = False,
):
    """Full ``srcdoc`` document for the sandboxed frame, plus the number of
    images that were held back (and, with ``with_links``, the kept links)."""
    if with_links:
        body, blocked, kept_links = sanitize_display_html(
            html, allow_images=allow_images, show_links=show_links, with_links=True
        )
    else:
        body, blocked = sanitize_display_html(
            html, allow_images=allow_images, show_links=show_links
        )
    doc = (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{frame_csp(allow_images)}\">"
        "<meta name=\"referrer\" content=\"no-referrer\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<style>{_FRAME_STYLE}</style></head><body>{body}</body></html>"
    )
    if with_links:
        return doc, blocked, kept_links
    return doc, blocked


def frame_sandbox(show_links: bool) -> str:
    """The iframe's ``sandbox`` value. Never ``allow-scripts`` or
    ``allow-same-origin``: with both absent the frame is an opaque origin that
    runs no code. Revealed links may open (only) a new top-level tab."""
    return "allow-popups allow-popups-to-escape-sandbox" if show_links else ""

