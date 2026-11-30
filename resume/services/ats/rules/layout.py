"""Layout checks — all read layer-2 geometry, nothing else."""
from ..results import fail, pass_, skip
from ..thresholds import (
    COLUMN_GUTTER_COVERAGE, DENSE_PAGE_TEXT_AREA_RATIO, MANY_DISTINCT_FONTS,
    MULTI_COLUMN_GUTTER_COVERAGE, MULTI_COLUMN_PAGE_SHARE, MULTI_COLUMN_SPLIT_RATIO,
    NARROW_MARGIN_PT, READING_ORDER_INVERSION, READING_ORDER_MIN_LINES, READING_ORDER_RISK,
    SAFE_BULLET_GLYPHS, SMALL_BODY_TEXT_PT, TABLE_LIKE_GAP_MULTIPLE, TABLE_LIKE_LINE_SHARE,
    TABLE_LIKE_MIN_COLUMNS, TABLE_LIKE_MIN_LINES, TEXT_OUTSIDE_PAGE_PT,
    TIGHT_LINE_PITCH_MULTIPLE,
)
from .helpers import guard, needs_geometry, needs_visual_lines, verdict


def _columnar(page, coverage_floor):
    gutter = page.gutter
    return bool(
        gutter
        and gutter.coverage >= coverage_floor
        and gutter.split_ratio >= MULTI_COLUMN_SPLIT_RATIO
    )


def multi_column_layout(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    pages = context.document.pages
    columnar = [page for page in pages if _columnar(page, MULTI_COLUMN_GUTTER_COVERAGE)]
    if not columnar or len(columnar) / len(pages) < MULTI_COLUMN_PAGE_SHARE:
        return pass_()
    return fail(*(
        f'page {page.index + 1}: gutter at x={page.gutter.x:.0f}pt, '
        f'{page.gutter.coverage:.0%} clear, {page.gutter.split_ratio:.0%} split'
        for page in columnar
    ))


def column_gutter(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    columnar = [page for page in context.document.pages
                if _columnar(page, COLUMN_GUTTER_COVERAGE)]
    return verdict(columnar, *(
        f'page {page.index + 1}: {page.gutter.width:.0f}pt channel at x={page.gutter.x:.0f}pt'
        for page in columnar
    ))


def _inverted_pages(document, floor):
    return [
        page for page in document.pages
        if len(page.lines) >= READING_ORDER_MIN_LINES and page.inversion_ratio >= floor
    ]


def reading_order_inversion(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    if not any(len(page.lines) >= READING_ORDER_MIN_LINES for page in context.document.pages):
        return skip('insufficient-data')
    bad = _inverted_pages(context.document, READING_ORDER_INVERSION)
    return verdict(bad, *(
        f'page {page.index + 1}: {page.inversion_ratio:.0%} of line pairs out of order'
        for page in bad
    ))


def reading_order_risk(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    if not any(len(page.lines) >= READING_ORDER_MIN_LINES for page in context.document.pages):
        return skip('insufficient-data')
    # The blocker owns anything past its own floor; this warning covers the band
    # below it, so one problem is never charged twice.
    if _inverted_pages(context.document, READING_ORDER_INVERSION):
        return skip('not-applicable')
    bad = _inverted_pages(context.document, READING_ORDER_RISK)
    return verdict(bad, *(
        f'page {page.index + 1}: {page.inversion_ratio:.0%} of line pairs out of order'
        for page in bad
    ))


def table_like_layout(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    lines = context.document.lines
    if len(lines) < TABLE_LIKE_MIN_LINES:
        return skip('insufficient-data')

    tabular = []
    for line in lines:
        gap_floor = max(line.font_size, 8.0) * TABLE_LIKE_GAP_MULTIPLE
        columns = 1
        previous = None
        for span in line.spans:
            if previous is not None and span.x0 - previous.x1 >= gap_floor:
                columns += 1
            previous = span
        if columns >= TABLE_LIKE_MIN_COLUMNS:
            tabular.append(line.text[:60])

    return verdict(
        len(tabular) / len(lines) >= TABLE_LIKE_LINE_SHARE and tabular,
        *tabular[:5],
    )


def text_in_margin_zone(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    if not (context.semantics.emails or context.semantics.phones):
        return skip('not-applicable')
    return verdict(context.semantics.contact_in_margin_zone,
                   'contact details sit in the header or footer band')


def tight_line_spacing(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    pitches = []
    for page in context.document.pages:
        for first, second in zip(page.lines, page.lines[1:]):
            pitch = second.top - first.top
            if 0 < pitch < 60 and first.font_size:
                pitches.append(pitch / first.font_size)
    if len(pitches) < 5:
        return skip('insufficient-data')
    pitches.sort()
    median = pitches[len(pitches) // 2]
    return verdict(median < TIGHT_LINE_PITCH_MULTIPLE,
                   f'median line pitch is {median:.2f}x the font size')


def small_body_text(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    size = context.document.modal_font_size
    if not size:
        return skip('insufficient-data')
    return verdict(size < SMALL_BODY_TEXT_PT, f'body text is {size:.1f}pt')


def many_distinct_fonts(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    count = context.document.distinct_font_refs
    if not count:
        return skip('insufficient-data')
    return verdict(count > MANY_DISTINCT_FONTS, f'{count} distinct fonts')


def narrow_page_margins(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    tight = []
    for page in context.document.pages:
        if not page.lines:
            continue
        smallest = min(page.margins)
        if smallest < NARROW_MARGIN_PT:
            tight.append(f'page {page.index + 1}: {smallest:.0f}pt margin')
    return verdict(tight, *tight)


def text_outside_page(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    outside = []
    for page in context.document.pages:
        for line in page.lines:
            if (line.x0 < -TEXT_OUTSIDE_PAGE_PT
                    or line.top < -TEXT_OUTSIDE_PAGE_PT
                    or line.x1 > page.width + TEXT_OUTSIDE_PAGE_PT
                    or line.bottom > page.height + TEXT_OUTSIDE_PAGE_PT):
                outside.append(f'page {page.index + 1}: {line.text[:40]}')
    return verdict(outside, *outside[:5])


def non_standard_bullet_glyphs(context):
    outcome = guard(context, needs_visual_lines)
    if outcome:
        return outcome
    glyphs = context.semantics.bullet_glyphs
    if not glyphs:
        return skip('not-applicable')
    odd = sorted(glyphs - SAFE_BULLET_GLYPHS)
    return verdict(odd, *odd)


def repeated_header_footer(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    if len(context.document.pages) < 2:
        return skip('not-applicable')
    heads = context.semantics.repeated_running_heads
    return verdict(heads, *heads[:3])


def dense_page(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    worst = max((page.text_area_ratio for page in context.document.pages), default=0.0)
    return verdict(worst > DENSE_PAGE_TEXT_AREA_RATIO, f'{worst:.0%} of a page is text')


CHECKS = {
    'MULTI_COLUMN_LAYOUT': multi_column_layout,
    'READING_ORDER_INVERSION': reading_order_inversion,
    'READING_ORDER_RISK': reading_order_risk,
    'COLUMN_GUTTER': column_gutter,
    'TABLE_LIKE_LAYOUT': table_like_layout,
    'TEXT_IN_MARGIN_ZONE': text_in_margin_zone,
    'TIGHT_LINE_SPACING': tight_line_spacing,
    'SMALL_BODY_TEXT': small_body_text,
    'MANY_DISTINCT_FONTS': many_distinct_fonts,
    'NARROW_PAGE_MARGINS': narrow_page_margins,
    'TEXT_OUTSIDE_PAGE': text_outside_page,
    'NON_STANDARD_BULLET_GLYPHS': non_standard_bullet_glyphs,
    'REPEATED_HEADER_FOOTER': repeated_header_footer,
    'DENSE_PAGE': dense_page,
}
