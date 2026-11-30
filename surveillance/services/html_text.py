"""HTML-to-text cleanup for job descriptions pulled from an ATS.

Greenhouse, Ashby, and Workday all hand back a posting's description as an
HTML fragment (divs/p/ul, no page chrome) rather than the plain text a resume
gets tailored against or a job detail page wants to render. This turns that
fragment into readable text: block tags become line breaks (headings as "#", list items as "- ") so
paragraphs and list items do not run together, and noise tags are dropped
before anything is read out.

Not a general page scraper - there's no chrome to strip or density heuristic
to run, since this is already scoped to a description field by the ATS API.
"""
import re
from html import unescape

import lxml.html

_STRIP_TAGS = ('script', 'style', 'noscript', 'svg', 'iframe', 'template')

_HEADING_TAGS = {'h1': 1, 'h2': 2, 'h3': 3, 'h4': 4, 'h5': 5, 'h6': 6}
_BOLD_TAGS = ('strong', 'b')

# Paragraph-level boundaries (a blank line separates them) vs. line-level
# ones (list items, <br>, table rows: just a newline, so lists stay tight).
_PARAGRAPH_TAGS = frozenset({'div', 'p', 'ul', 'ol', 'section', 'article', 'table'} | set(_HEADING_TAGS))
_LINE_TAGS = frozenset({'br', 'tr', 'td'})

MAX_CHARS = 40_000


def _clean_block(value):
    if not value:
        return ''
    value = value.replace('\xa0', ' ')
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in value.splitlines()]
    out, blank = [], False
    for line in lines:
        if line:
            out.append(line)
            blank = False
        elif not blank and out:
            out.append('')
            blank = True
    return '\n'.join(out).strip()


def _is_bold_only(node):
    """A paragraph whose whole text is bold is a section label in practice
    ("<p><strong>Requirements</strong></p>"), so it is rendered as a heading."""
    if node.tag not in ('p', 'div') or (node.text or '').strip():
        return False
    kids = [c for c in node if isinstance(c.tag, str)]
    return (
        len(kids) == 1 and kids[0].tag in _BOLD_TAGS
        and not (kids[0].tail or '').strip()
        and bool(kids[0].text_content().strip())
    )


def _block_text(root):
    """Markdown-ish text: headings as '#', list items as '- ', everything
    else plain. Inline emphasis and link syntax are dropped on purpose -
    they cost tokens without adding meaning for resume tailoring."""
    parts = []

    def walk(node):
        tag = node.tag
        prefix = suffix = ''
        if tag in _HEADING_TAGS:
            prefix, suffix = '\n\n' + '#' * min(_HEADING_TAGS[tag] + 1, 4) + ' ', '\n\n'
        elif _is_bold_only(node):
            prefix, suffix = '\n\n### ', '\n\n'
        elif tag == 'li':
            prefix, suffix = '\n- ', ''
        elif tag in _PARAGRAPH_TAGS:
            prefix = suffix = '\n\n'
        elif tag in _LINE_TAGS:
            prefix = suffix = '\n'
        parts.append(prefix)
        if node.text:
            parts.append(node.text)
        for child in node:
            if isinstance(child.tag, str):
                walk(child)
            if child.tail:
                parts.append(child.tail)
        parts.append(suffix)

    walk(root)
    return _clean_block(''.join(parts))


def _unescape_if_entity_encoded(html):
    """Greenhouse returns its description HTML entity-encoded
    ("&lt;p&gt;..."), which parses as literal text and leaves visible tags in
    the output. Decode (at most twice) when there are no real tags."""
    for _ in range(2):
        if '<' in html or '&lt;' not in html:
            break
        html = unescape(html)
    return html


def html_to_text(html):
    """Plain, paragraph-preserving text from an ATS description fragment.

    Returns '' for empty/whitespace-only input, and returns the input
    unchanged if it doesn't parse as HTML (e.g. it was already plain text).
    """
    if not html or not html.strip():
        return ''
    html = _unescape_if_entity_encoded(html)
    try:
        doc = lxml.html.fragment_fromstring(html, create_parent='div')
    except lxml.etree.ParserError:
        return html.strip()[:MAX_CHARS]

    for tag in _STRIP_TAGS:
        for element in list(doc.iter(tag)):
            element.drop_tree()

    return _block_text(doc)[:MAX_CHARS]
