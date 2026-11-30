"""Parseability checks — can software recover characters from this file at all."""
from ..results import fail, pass_, skip
from ..thresholds import (
    FILE_TOO_LARGE_BYTES, GARBLED_LEXICON_RATIO, GARBLED_MIN_WORDS, GARBLED_VOWELLESS_RATIO,
    GARBLED_MIN_CHARS, HIGH_IMAGE_COVERAGE, IMAGE_ONLY_CHARS_PER_PAGE, IMAGE_ONLY_COVERAGE,
    IMAGE_ONLY_PAGE_SHARE,
    KNOWN_PAGE_SIZES_PT, LARGE_FILE_BYTES, LIGATURE_MIN_COUNT,
    LOST_WORD_SPACING_RATIO, LOW_TEXT_DENSITY_WORDS_PER_PAGE, MIN_TEXT_CHARS,
    PAGE_SIZE_TOLERANCE_PT, PRIVATE_USE_CHAR_RATIO, REPLACEMENT_CHAR_RATIO,
    VERTICAL_TEXT_MIN_CHARS, WHITE_TEXT_MIN_CHARS,
)
from .helpers import guard, needs_geometry, needs_text, verdict


def encrypted_pdf(context):
    return verdict(context.raw.metadata.is_encrypted, 'the file is password protected')


def xfa_form(context):
    return verdict(context.raw.metadata.is_xfa, 'the file declares an XFA form')


def pdf_portfolio(context):
    return verdict(context.raw.metadata.is_collection, 'the file declares a /Collection')


def file_too_large(context):
    size = context.raw.file_size
    if not size:
        return skip('insufficient-data')
    return verdict(size > FILE_TOO_LARGE_BYTES, f'{size // 1000} kB')


def large_file_size(context):
    size = context.raw.file_size
    if not size:
        return skip('insufficient-data')
    return verdict(size > LARGE_FILE_BYTES, f'{size // 1000} kB')


def no_text_layer(context):
    if context.raw.metadata.is_encrypted:
        return skip('encrypted')
    count = context.document.char_count
    # A degraded read still produced text, from the fallback reader — judge
    # that, rather than skipping as though nothing could be read.
    if not context.raw.operators_available and not count:
        return skip('no-operators')
    return verdict(count < MIN_TEXT_CHARS, f'{count} characters extracted')


def image_only_document(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    pages = context.document.pages
    if not pages:
        return skip('insufficient-data')
    scanned = [
        page for page in pages
        if page.image_coverage >= IMAGE_ONLY_COVERAGE
        and page.char_count < IMAGE_ONLY_CHARS_PER_PAGE
    ]
    return verdict(
        len(scanned) / len(pages) >= IMAGE_ONLY_PAGE_SHARE and scanned,
        f'{len(scanned)} of {len(pages)} pages are image with little text',
    )


def garbled_text(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    # The word floor exists so a two-line document is not judged on nothing.
    # But "plenty of characters that barely form words" is itself the strongest
    # evidence of garbling, so a high character count lifts the floor — the
    # original gate skipped exactly the files this check is for.
    if (context.document.word_count < GARBLED_MIN_WORDS
            and context.document.char_count < GARBLED_MIN_CHARS):
        return skip('insufficient-data')
    # English-only: the lexicon test has no meaning against another language.
    if not context.semantics.is_english and \
            context.semantics.vowelless_ratio <= GARBLED_VOWELLESS_RATIO:
        return skip('not-english')
    semantics = context.semantics
    if semantics.vowelless_ratio > GARBLED_VOWELLESS_RATIO:
        return fail(f'{semantics.vowelless_ratio:.0%} of words contain no vowel')
    if semantics.lexicon_ratio < GARBLED_LEXICON_RATIO and semantics.lexicon_ratio < 0.02:
        return fail(f'only {semantics.lexicon_ratio:.1%} of words are recognisable English')
    return pass_()


def type3_font(context):
    fonts = context.raw.fonts
    if not fonts:
        return skip('insufficient-data')
    bad = [font.base_font or font.ref for font in fonts if font.subtype == '/Type3']
    return verdict(bad, *bad)


def non_embedded_fonts(context):
    fonts = context.raw.fonts
    if not fonts:
        return skip('insufficient-data')
    bad = [font.base_font or font.ref for font in fonts if not font.embedded]
    return verdict(bad, *bad)


def replacement_characters(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    ratio = context.semantics.replacement_char_ratio
    return verdict(ratio > REPLACEMENT_CHAR_RATIO, f'{ratio:.1%} of characters')


def private_use_characters(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    ratio = context.semantics.private_use_char_ratio
    return verdict(ratio > PRIVATE_USE_CHAR_RATIO, f'{ratio:.1%} of characters')


def ligature_characters(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    count = context.semantics.ligature_count
    return verdict(count >= LIGATURE_MIN_COUNT, f'{count} ligature characters')


def white_text(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    white = 0
    for page in context.document.pages:
        for line in page.lines:
            for span in line.spans:
                if span.color and all(component >= 0.99 for component in span.color):
                    white += len(span.text)
    return verdict(white >= WHITE_TEXT_MIN_CHARS, f'{white} characters drawn in white')


def low_text_density(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    pages = context.document.pages
    if not pages:
        return skip('insufficient-data')
    per_page = context.document.word_count / len(pages)
    return verdict(per_page < LOW_TEXT_DENSITY_WORDS_PER_PAGE,
                   f'{per_page:.0f} words per page')


def high_image_coverage(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    worst = max((page.image_coverage for page in context.document.pages), default=0.0)
    return verdict(worst >= HIGH_IMAGE_COVERAGE, f'{worst:.0%} of a page')


def lost_word_spacing(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    ratio = context.semantics.long_token_ratio
    return verdict(ratio > LOST_WORD_SPACING_RATIO,
                   f'{ratio:.1%} of words are longer than 24 characters')


def vertical_text(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    rotated = sum(
        len(item.text) for page in context.raw.pages
        for item in page.items if not item.upright and item.text.strip()
    )
    return verdict(rotated >= VERTICAL_TEXT_MIN_CHARS, f'{rotated} characters set vertically')


def rotated_pages(context):
    if not context.raw.pages:
        return skip('insufficient-data')
    rotated = [index for index, page in enumerate(context.raw.pages, start=1)
               if page.rotation % 360 != 0]
    return verdict(rotated, *(f'page {index}' for index in rotated))


def acroform_fields(context):
    count = context.raw.metadata.acroform_field_count
    return verdict(count > 0, f'{count} form fields')


def non_standard_page_size(context):
    if not context.raw.pages:
        return skip('insufficient-data')
    odd = []
    for index, page in enumerate(context.raw.pages, start=1):
        if not _known_size(page.width, page.height):
            odd.append(f'page {index}: {page.width:.0f} x {page.height:.0f} pt')
    return verdict(odd, *odd)


def _known_size(width, height):
    for expected_width, expected_height in KNOWN_PAGE_SIZES_PT.values():
        for candidate in ((expected_width, expected_height), (expected_height, expected_width)):
            if abs(width - candidate[0]) <= PAGE_SIZE_TOLERANCE_PT and \
                    abs(height - candidate[1]) <= PAGE_SIZE_TOLERANCE_PT:
                return True
    return False


def untagged_pdf(context):
    return verdict(not context.raw.metadata.is_tagged, 'no /MarkInfo /Marked true')


def missing_document_language(context):
    return verdict(not context.raw.metadata.language, 'no /Lang entry')


def degraded_text_extraction(context):
    """The two readers disagreed badly enough that the fallback is in play."""
    geometry_chars, fallback_chars = context.raw.extraction_counts
    if not context.raw.degraded_extraction:
        return pass_()
    return fail(
        f'the geometry reader recovered {geometry_chars} characters where a second reader '
        f'recovered {fallback_chars}; layout checks could not run'
    )


def truncated_analysis(context):
    return verdict(context.raw.truncated,
                   f'{context.raw.page_count} pages, only the first were analysed')


CHECKS = {
    'NO_TEXT_LAYER': no_text_layer,
    'IMAGE_ONLY_DOCUMENT': image_only_document,
    'GARBLED_TEXT': garbled_text,
    'TYPE3_FONT': type3_font,
    'FILE_TOO_LARGE': file_too_large,
    'ENCRYPTED_PDF': encrypted_pdf,
    'XFA_FORM': xfa_form,
    'PDF_PORTFOLIO': pdf_portfolio,
    'REPLACEMENT_CHARACTERS': replacement_characters,
    'PRIVATE_USE_CHARACTERS': private_use_characters,
    'LIGATURE_CHARACTERS': ligature_characters,
    'NON_EMBEDDED_FONTS': non_embedded_fonts,
    'WHITE_TEXT': white_text,
    'LOW_TEXT_DENSITY': low_text_density,
    'HIGH_IMAGE_COVERAGE': high_image_coverage,
    'LOST_WORD_SPACING': lost_word_spacing,
    'VERTICAL_TEXT': vertical_text,
    'ROTATED_PAGES': rotated_pages,
    'ACROFORM_FIELDS': acroform_fields,
    'NON_STANDARD_PAGE_SIZE': non_standard_page_size,
    'UNTAGGED_PDF': untagged_pdf,
    'MISSING_DOCUMENT_LANGUAGE': missing_document_language,
    'LARGE_FILE_SIZE': large_file_size,
    'DEGRADED_TEXT_EXTRACTION': degraded_text_extraction,
    'TRUNCATED_ANALYSIS': truncated_analysis,
}
