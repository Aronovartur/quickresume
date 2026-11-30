"""
Display-time HTML for job descriptions.

A job description reaches the database in one of three shapes, and the page has
to read well for all of them:

  * an HTML fragment (older scrapes, pasted postings, Lever/Greenhouse content
    stored before the HTML-to-text cleanup existed) — shown as tags would be
    if it were a plain-text box, which is the bug this fixes;
  * entity-encoded HTML ("&lt;p&gt;...", how Greenhouse delivers it);
  * the Markdown-ish text surveillance.services.html_text produces ("## " /
    "### " headings, "- " list items, blank-line paragraphs).

render_job_description() returns safe HTML for any of them. Nothing here
trusts the input: the text comes from third-party career sites, so HTML goes
through an allow-list sanitizer (unknown tags are unwrapped, dangerous ones
dropped with their contents, every attribute removed except a vetted link
href) and plain text is escaped before it is wrapped in tags.
"""
import re
from html import escape, unescape
from urllib.parse import urlparse

import lxml.html
from django.utils.safestring import mark_safe

MAX_CHARS = 100_000

_ALLOWED_TAGS = frozenset({
    'p', 'br', 'hr', 'div', 'span', 'ul', 'ol', 'li', 'strong', 'b', 'em', 'i', 'u',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'a',
    'table', 'thead', 'tbody', 'tr', 'td', 'th',
})
# Dropped together with everything inside them — unwrapping these would leak
# their contents (script source, style rules) into the page as text.
_DROP_WITH_CONTENT = frozenset({
    'script', 'style', 'noscript', 'svg', 'iframe', 'object', 'embed', 'template',
    'form', 'input', 'button', 'textarea', 'select', 'head', 'title', 'meta', 'link',
    'img', 'video', 'audio', 'canvas',
})
_SAFE_SCHEMES = ('http', 'https', 'mailto')

_HTML_TAG = re.compile(
    r'</?(?:p|div|ul|ol|li|br|hr|strong|b|em|i|u|h[1-6]|span|a|table|tr|td|th|blockquote)\b[^>]*>', re.I,
)
_ENCODED_TAG = re.compile(r'&lt;/?(?:p|div|ul|ol|li|br|strong|b|em|h[1-6]|span|a)\b', re.I)
_HEADING_LINE = re.compile(r'^(#{1,6})\s+(.*\S)\s*$')
_BULLET_LINE = re.compile(r'^\s*[-*•]\s+(.*\S)\s*$')


def looks_like_html(text):
    return bool(_HTML_TAG.search(text) or _ENCODED_TAG.search(text))


def _safe_href(href):
    href = (href or '').strip()
    try:
        scheme = urlparse(href).scheme.lower()
    except ValueError:
        return ''
    return href if scheme in _SAFE_SCHEMES else ''


def _sanitize(html):
    for _ in range(2):
        if '<' in html or '&lt;' not in html:
            break
        html = unescape(html)
    try:
        doc = lxml.html.fragment_fromstring(html, create_parent='div')
    except lxml.etree.ParserError:
        return escape(html)

    for el in list(doc.iter()):
        if el is doc:
            continue
        if not any(ancestor is doc for ancestor in el.iterancestors()):
            continue  # already removed along with a dropped parent
        tag = el.tag
        if not isinstance(tag, str):  # comment / processing instruction
            el.drop_tree()
        elif tag in _DROP_WITH_CONTENT:
            el.drop_tree()
        elif tag not in _ALLOWED_TAGS:
            el.drop_tag()
        else:
            href = _safe_href(el.get('href')) if tag == 'a' else ''
            for name in list(el.attrib):
                del el.attrib[name]
            if tag == 'a' and href:
                el.set('href', href)
                el.set('target', '_blank')
                el.set('rel', 'noopener noreferrer')

    out = [escape(doc.text or '')]
    out.extend(lxml.html.tostring(child, encoding='unicode') for child in doc)
    return ''.join(out)


def _text_to_html(text):
    """Markdown-ish text (see html_text._block_text) -> HTML. Escapes everything."""
    blocks, paragraph, items = [], [], []

    def flush_paragraph():
        if paragraph:
            blocks.append('<p>' + '<br>'.join(escape(line) for line in paragraph) + '</p>')
            paragraph.clear()

    def flush_items():
        if items:
            blocks.append('<ul>' + ''.join(f'<li>{escape(item)}</li>' for item in items) + '</ul>')
            items.clear()

    for line in text.splitlines():
        stripped = line.strip()
        heading = _HEADING_LINE.match(stripped)
        bullet = _BULLET_LINE.match(line)
        if not stripped:
            flush_paragraph()
            flush_items()
        elif heading:
            flush_paragraph()
            flush_items()
            level = min(len(heading.group(1)) + 1, 6)  # the page's own title is the h1
            blocks.append(f'<h{level}>{escape(heading.group(2))}</h{level}>')
        elif bullet:
            flush_paragraph()
            items.append(bullet.group(1))
        else:
            flush_items()
            paragraph.append(stripped)
    flush_paragraph()
    flush_items()
    return ''.join(blocks)


def render_job_description(content):
    """Safe HTML for a stored job description, whatever shape it was stored in."""
    text = (content or '').replace('\r\n', '\n').strip()[:MAX_CHARS]
    if not text:
        return mark_safe('')
    html = _sanitize(text) if looks_like_html(text) else _text_to_html(text)
    return mark_safe(html)
