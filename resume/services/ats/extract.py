"""
Layer 1 -> Layer 2: PDF bytes to geometry.

This is the only module in the package that imports a PDF library. pypdf
supplies document-level facts; pdfplumber supplies the per-character geometry
that ``extract_text()`` throws away.

Everything else in the package works against the dataclasses in ``types.py``, so
it can be tested with no PDF at all.
"""
import statistics
from collections import Counter

from .thresholds import (
    DEGRADED_EXTRACTION_RATIO, GUTTER_MIN_WIDTH_PT, MAX_PAGES_ANALYZED,
    MIN_FALLBACK_CHARS,
)
from .types import (
    DocumentMetadata, ExtractedDocument, FontFact, Gutter, ImageBox, LinkAnnotation,
    PageGeometry, RawExtraction, RawPage, TextItem, TextLine,
)

_FONT_FILE_KEYS = ('/FontFile', '/FontFile2', '/FontFile3')


# --------------------------------------------------------------------------- #
# Layer 1
# --------------------------------------------------------------------------- #

def harvest(path_or_file, *, file_name='', file_size=0, max_pages=MAX_PAGES_ANALYZED):
    """Read a PDF into a RawExtraction. Never raises on a merely broken file."""
    import pdfplumber

    metadata, fonts, page_count, encrypted = _document_facts(path_or_file)
    if encrypted:
        # Nothing below can read a locked file, and saying so is the honest
        # answer rather than an empty document that looks like a blank resume.
        return RawExtraction(
            file_name=file_name, file_size=file_size, page_count=page_count,
            metadata=metadata, fonts=tuple(fonts), operators_available=False,
        )

    pages = []
    truncated = False
    operators_available = True
    try:
        with pdfplumber.open(path_or_file) as pdf:
            page_count = len(pdf.pages)
            truncated = page_count > max_pages
            for page in pdf.pages[:max_pages]:
                pages.append(_harvest_page(page))
    except Exception:
        operators_available = False

    # Cross-check the geometry reader against a second, independent one. They
    # fail differently: the geometry reader returns *nothing at all* for a font
    # whose encoding it cannot decode — no error, no warning, just an empty
    # page — and a report built on the 3% it did read would state every
    # conclusion with full confidence. Two readers disagreeing is the only
    # cheap signal that this happened.
    geometry_chars = sum(
        len(item.text) for page in pages for item in page.items if item.text.strip()
    )
    fallback_page_texts = _fallback_text(path_or_file, max_pages)
    fallback_text = '\n\n'.join(text for text in fallback_page_texts if text)
    degraded = (
        len(fallback_text) >= MIN_FALLBACK_CHARS
        and geometry_chars < len(fallback_text) * DEGRADED_EXTRACTION_RATIO
    )

    if degraded:
        # Keep the page boxes — width, height, rotation and images are still
        # true, and the checks that read them stay meaningful. Drop the items:
        # a fraction of a document's characters is not a document, and every
        # geometry check must skip rather than conclude from them.
        pages = [
            RawPage(width=page.width, height=page.height, rotation=page.rotation,
                    items=(), images=page.images, links=page.links)
            for page in pages
        ]

    return RawExtraction(
        file_name=file_name,
        file_size=file_size,
        magic_bytes_ok=_magic_ok(path_or_file),
        page_count=page_count,
        truncated=truncated,
        pages=tuple(pages),
        fonts=tuple(fonts),
        metadata=metadata,
        operators_available=operators_available and bool(pages) and not degraded,
        fallback_text=fallback_text if degraded else '',
        fallback_page_texts=tuple(fallback_page_texts) if degraded else (),
        degraded_extraction=degraded,
        extraction_counts=(geometry_chars, len(fallback_text)),
    )


def _fallback_text(path_or_file, max_pages):
    """Plain text from the document-level reader, for cross-checking.

    Its output needs cleaning: on a CID font it hands back UTF-16 code units
    decoded one byte at a time, so every character arrives followed by a NUL.
    Stripping those recovers the real text.
    """
    from pypdf import PdfReader

    try:
        if hasattr(path_or_file, 'seek'):
            path_or_file.seek(0)
        reader = PdfReader(path_or_file)
        pages = [(page.extract_text() or '') for page in reader.pages[:max_pages]]
    except Exception:
        return ''
    finally:
        try:
            if hasattr(path_or_file, 'seek'):
                path_or_file.seek(0)
        except Exception:
            pass

    return [page.replace('\x00', '').strip() for page in pages]


def _magic_ok(path_or_file):
    try:
        if hasattr(path_or_file, 'read'):
            position = path_or_file.tell()
            path_or_file.seek(0)
            head = path_or_file.read(5)
            path_or_file.seek(position)
        else:
            with open(path_or_file, 'rb') as handle:
                head = handle.read(5)
        return head[:4] == b'%PDF'
    except Exception:
        return True   # unknown is not the same as broken


def _document_facts(path_or_file):
    """Document-level facts from pypdf. Returns (metadata, fonts, pages, encrypted)."""
    from pypdf import PdfReader

    try:
        if hasattr(path_or_file, 'seek'):
            path_or_file.seek(0)
        reader = PdfReader(path_or_file)
    except Exception:
        return DocumentMetadata(), [], 0, False

    encrypted = bool(getattr(reader, 'is_encrypted', False))
    root = {}
    try:
        root = reader.trailer['/Root']
    except Exception:
        root = {}

    def get(key, default=''):
        try:
            value = root.get(key)
            return value if value is not None else default
        except Exception:
            return default

    acroform = get('/AcroForm', None) or {}
    try:
        fields = acroform.get('/Fields') or []
    except Exception:
        fields = []
    try:
        mark_info = get('/MarkInfo', None) or {}
        is_tagged = bool(mark_info.get('/Marked'))
    except Exception:
        is_tagged = False

    info = {}
    try:
        info = reader.metadata or {}
    except Exception:
        info = {}

    metadata = DocumentMetadata(
        producer=str(info.get('/Producer', '') or ''),
        creator=str(info.get('/Creator', '') or ''),
        title=str(info.get('/Title', '') or ''),
        author=str(info.get('/Author', '') or ''),
        language=str(get('/Lang', '') or ''),
        pdf_version=str(getattr(reader, 'pdf_header', '') or ''),
        is_encrypted=encrypted,
        is_xfa=bool(_safe_get(acroform, '/XFA')),
        is_collection=bool(get('/Collection', None)),
        is_tagged=is_tagged,
        has_acroform=bool(fields),
        acroform_field_count=len(fields),
    )

    page_count = 0
    fonts = []
    if not encrypted:
        try:
            page_count = len(reader.pages)
            fonts = _fonts(reader, MAX_PAGES_ANALYZED)
        except Exception:
            pass

    return metadata, fonts, page_count, encrypted


def _safe_get(mapping, key):
    try:
        return mapping.get(key)
    except Exception:
        return None


def _fonts(reader, max_pages):
    """Font facts read off the font objects themselves, deduplicated by ref."""
    seen = {}
    for page in reader.pages[:max_pages]:
        try:
            resources = page['/Resources']
            font_dict = resources.get('/Font') or {}
        except Exception:
            continue
        for ref, font in _items(font_dict):
            if ref in seen:
                continue
            try:
                font = font.get_object()
                subtype = str(font.get('/Subtype', '') or '')
                base_font = str(font.get('/BaseFont', '') or '')
                seen[ref] = FontFact(
                    ref=str(ref), subtype=subtype, base_font=base_font,
                    embedded=_is_embedded(font),
                )
            except Exception:
                seen[ref] = FontFact(ref=str(ref))
    return list(seen.values())


def _items(mapping):
    try:
        return list(mapping.items())
    except Exception:
        return []


def _is_embedded(font):
    """True when the font programme travels with the file."""
    try:
        descendants = font.get('/DescendantFonts')
        if descendants:
            font = descendants[0].get_object()
        descriptor = font.get('/FontDescriptor')
        if descriptor is None:
            # The 14 standard fonts have no descriptor and need no embedding.
            base = str(font.get('/BaseFont', '') or '')
            return _is_standard_14(base)
        descriptor = descriptor.get_object()
        return any(key in descriptor for key in _FONT_FILE_KEYS)
    except Exception:
        return True   # do not accuse on a read failure


_STANDARD_14 = (
    'courier', 'helvetica', 'times', 'symbol', 'zapfdingbats', 'arial',
)


def _is_standard_14(base_font):
    name = base_font.lower().split('+')[-1]
    return any(name.startswith(family) for family in _STANDARD_14)


def _harvest_page(page):
    """One pdfplumber page -> RawPage, in content-stream order."""
    items = []
    for index, char in enumerate(page.chars):
        # page.chars preserves content-stream order. Do not sort before
        # recording the index — that order *is* the reading-order signal.
        items.append(TextItem(
            text=char.get('text', ''),
            x0=float(char.get('x0', 0.0)),
            x1=float(char.get('x1', 0.0)),
            top=float(char.get('top', 0.0)),
            bottom=float(char.get('bottom', 0.0)),
            size=float(char.get('size', 0.0) or 0.0),
            font_ref=str(char.get('fontname', '') or ''),
            upright=bool(char.get('upright', True)),
            color=_as_tuple(char.get('non_stroking_color')),
            stream_index=index,
        ))

    images = tuple(
        ImageBox(
            x0=float(image.get('x0', 0.0)), x1=float(image.get('x1', 0.0)),
            top=float(image.get('top', 0.0)), bottom=float(image.get('bottom', 0.0)),
        )
        for image in page.images
    )

    return RawPage(
        width=float(page.width), height=float(page.height),
        rotation=int(page.rotation or 0),
        items=tuple(items), images=images, links=_links(page),
    )


def _as_tuple(value):
    if value is None:
        return ()
    if isinstance(value, (int, float)):
        return (float(value),)
    try:
        return tuple(float(component) for component in value)
    except Exception:
        return ()


def _links(page):
    out = []
    for hyperlink in list(getattr(page, 'hyperlinks', []) or []):
        uri = hyperlink.get('uri') or ''
        if not uri:
            continue
        out.append(LinkAnnotation(
            uri=str(uri),
            x0=float(hyperlink.get('x0', 0.0)), x1=float(hyperlink.get('x1', 0.0)),
            top=float(hyperlink.get('top', 0.0)), bottom=float(hyperlink.get('bottom', 0.0)),
        ))
    return tuple(out)


# --------------------------------------------------------------------------- #
# Layer 2
# --------------------------------------------------------------------------- #

def build_document(raw):
    """RawExtraction -> ExtractedDocument. Pure geometry, no PDF library."""
    pages = tuple(_page_geometry(index, page) for index, page in enumerate(raw.pages))

    page_texts = ['\n'.join(line.text for line in page.lines) for page in pages]
    full_text = '\n\n'.join(text for text in page_texts if text)

    # When the geometry reader came back nearly empty, the words are whatever
    # the second reader recovered. The coordinates stay gone — every geometry
    # check skips — but the text checks get the real document instead of a
    # tenth of it, lines included: headings, bullets and role lines are all read
    # off lines, and leaving those empty makes a full resume look like a blank
    # one.
    if raw.degraded_extraction and raw.fallback_text:
        full_text = raw.fallback_text
        pages = _fallback_pages(raw)

    sizes = Counter()
    refs = Counter()
    for page in pages:
        for line in page.lines:
            for span in line.spans:
                if span.size:
                    sizes[round(span.size, 1)] += len(span.text)
                if span.font_ref:
                    refs[span.font_ref] += len(span.text)

    return ExtractedDocument(
        raw=raw,
        pages=pages,
        full_text=full_text,
        char_count=len(full_text),
        word_count=len(full_text.split()),
        modal_font_size=sizes.most_common(1)[0][0] if sizes else 0.0,
        modal_font_ref=refs.most_common(1)[0][0] if refs else '',
        distinct_font_refs=len(refs),
    )


def _fallback_pages(raw):
    """Page geometry carrying text-only lines recovered by the second reader.

    The boxes are real; the line coordinates are not, and nothing reads them —
    `operators_available` is False in this mode, so every geometry check skips.
    """
    boxes = raw.pages or (None,) * len(raw.fallback_page_texts)
    pages = []
    for index, text in enumerate(raw.fallback_page_texts):
        box = boxes[index] if index < len(boxes) and boxes[index] is not None else None
        lines = tuple(
            TextLine(text=row, x0=0.0, x1=0.0, top=float(row_index), bottom=float(row_index),
                     font_size=0.0, font_ref='', mean_stream_index=float(row_index),
                     page_index=index)
            for row_index, row in enumerate(text.splitlines()) if row.strip()
        )
        pages.append(PageGeometry(
            index=index,
            width=box.width if box else 0.0,
            height=box.height if box else 0.0,
            rotation=box.rotation if box else 0,
            lines=lines,
            char_count=len(text),
            word_count=len(text.split()),
        ))
    return tuple(pages)


def _page_geometry(index, page):
    lines = _group_lines(index, page.items)
    text_chars = sum(len(line.text) for line in lines)

    image_area = sum(image.area for image in page.images)
    page_area = max(page.width * page.height, 1.0)

    return PageGeometry(
        index=index,
        width=page.width,
        height=page.height,
        rotation=page.rotation,
        lines=tuple(lines),
        inversion_ratio=_inversion_ratio(lines),
        gutter=_gutter(page, lines),
        margins=_margins(page, lines),
        text_area_ratio=_text_area_ratio(page, lines),
        image_coverage=min(1.0, image_area / page_area),
        char_count=text_chars,
        word_count=sum(len(line.text.split()) for line in lines),
    )


def _group_lines(page_index, items):
    """Group text items into lines by vertical band, then order left to right."""
    upright = [item for item in items if item.upright and item.text.strip()]
    if not upright:
        return []

    # Tolerance scales with type size: 8pt text and 24pt headings do not share a
    # sensible fixed threshold.
    rows = []
    for item in sorted(upright, key=lambda i: (round(i.top, 1), i.x0)):
        tolerance = max(1.5, (item.size or 10.0) * 0.45)
        if rows and abs(item.top - rows[-1][0]) <= tolerance:
            rows[-1][1].append(item)
        else:
            rows.append((item.top, [item]))

    lines = []
    for top, row in rows:
        row = sorted(row, key=lambda i: i.x0)
        text = _join(row)
        if not text.strip():
            continue
        sizes = Counter(round(item.size, 1) for item in row if item.size)
        refs = Counter(item.font_ref for item in row if item.font_ref)
        lines.append(TextLine(
            text=text,
            x0=min(item.x0 for item in row),
            x1=max(item.x1 for item in row),
            top=min(item.top for item in row),
            bottom=max(item.bottom for item in row),
            font_size=sizes.most_common(1)[0][0] if sizes else 0.0,
            font_ref=refs.most_common(1)[0][0] if refs else '',
            mean_stream_index=statistics.fmean(item.stream_index for item in row),
            page_index=page_index,
            spans=tuple(row),
        ))
    return lines


def _join(row):
    """Concatenate a row's characters, inserting a space where one is implied."""
    out = []
    previous = None
    for item in row:
        if previous is not None:
            gap = item.x0 - previous.x1
            if gap > max(0.8, (item.size or 10.0) * 0.18) and not out[-1].endswith(' '):
                out.append(' ')
        out.append(item.text)
        previous = item
    return ''.join(out).strip()


def _inversion_ratio(lines):
    """Share of adjacent line pairs whose stream order disagrees with geometry."""
    if len(lines) < 2:
        return 0.0
    inversions = sum(
        1 for first, second in zip(lines, lines[1:])
        if second.mean_stream_index < first.mean_stream_index
    )
    return round(inversions / (len(lines) - 1), 4)


def _gutter(page, lines):
    """The widest full-height empty vertical band, with its split ratio.

    Both numbers matter and neither alone is enough. Coverage says the band
    stays clear down the page; split ratio says there is real text on both sides
    of it. A resume with a wide right margin has coverage 1.0 and a split ratio
    near 0 — one wide column with a stub beside it, not two columns.
    """
    spans = [span for line in lines for span in line.spans]
    if len(spans) < 20:
        return None

    left = min(span.x0 for span in spans)
    right = max(span.x1 for span in spans)
    if right - left < GUTTER_MIN_WIDTH_PT * 2:
        return None

    text_top = min(span.top for span in spans)
    text_bottom = max(span.bottom for span in spans)
    text_height = max(text_bottom - text_top, 1.0)

    # Sample the band in 2pt columns and find the widest clear run.
    step = 2.0
    columns = int((right - left) / step) + 1
    covered = [0.0] * columns

    # Occupancy is measured per span. A line is not the right unit here: text
    # in two columns at the same vertical position groups into a single line
    # spanning both, which would hide the very gutter this is looking for.
    for span in spans:
        start = max(0, int((span.x0 - left) / step))
        end = min(columns - 1, int((span.x1 - left) / step))
        height = max(span.bottom - span.top, 1.0)
        for column in range(start, end + 1):
            covered[column] += height

    best = None
    run_start = None
    for column in range(columns):
        clear = covered[column] == 0.0
        if clear and run_start is None:
            run_start = column
        elif not clear and run_start is not None:
            best = _wider(best, run_start, column - 1)
            run_start = None
    if run_start is not None:
        best = _wider(best, run_start, columns - 1)

    if best is None:
        return None

    start, end = best
    x = left + start * step
    width = (end - start + 1) * step
    if width < GUTTER_MIN_WIDTH_PT:
        return None
    # A band touching either outer edge is a margin, not a gutter.
    if start == 0 or end == columns - 1:
        return None

    middle = x + width / 2
    left_spans = sum(1 for span in spans if span.x1 <= middle)
    right_spans = sum(1 for span in spans if span.x0 >= middle)
    total = left_spans + right_spans
    split_ratio = min(left_spans, right_spans) / total if total else 0.0

    return Gutter(
        x=round(x, 2), width=round(width, 2),
        coverage=round(_coverage(spans, x, width, text_height), 4),
        split_ratio=round(split_ratio, 4),
    )


def _wider(best, start, end):
    if best is None or (end - start) > (best[1] - best[0]):
        return (start, end)
    return best


def _coverage(spans, x, width, text_height):
    """Fraction of the text-bearing height the band stays clear."""
    blocked = 0.0
    for span in spans:
        if span.x0 < x + width and span.x1 > x:
            blocked += max(span.bottom - span.top, 1.0)
    return max(0.0, 1.0 - blocked / text_height)


def _margins(page, lines):
    if not lines:
        return (0.0, 0.0, 0.0, 0.0)
    left = min(line.x0 for line in lines)
    top = min(line.top for line in lines)
    right = page.width - max(line.x1 for line in lines)
    bottom = page.height - max(line.bottom for line in lines)
    return (round(left, 2), round(top, 2), round(right, 2), round(bottom, 2))


def _text_area_ratio(page, lines):
    if not lines:
        return 0.0
    area = sum((line.x1 - line.x0) * (line.bottom - line.top) for line in lines)
    return round(min(1.0, area / max(page.width * page.height, 1.0)), 4)
