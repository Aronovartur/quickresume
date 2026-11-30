"""
Layer 1 and layer 2 dataclasses.

The single most valuable structural idea here: **the extraction layer never
names its PDF library**. Nothing below knows what produced these objects, so the
same engine runs over pypdf + pdfplumber, over a different reader, or over a
hand-built fixture with no PDF at all. That is what makes the rules testable.

Everything is frozen so a check cannot mutate shared context.

Geometry is normalised to a **top-left origin, in points**.
"""
from dataclasses import dataclass, field


# --------------------------------------------------------------------------- #
# Layer 1 — what a reader handed back, unmassaged
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class TextItem:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    size: float
    # Read font facts from the font object itself, never from a synthesised CSS
    # family name: the CSS family is a guess, the PostScript name
    # ("ABCDEE+Calibri") is a fact.
    font_ref: str
    upright: bool = True
    color: tuple = ()
    stream_index: int = 0


@dataclass(frozen=True)
class FontFact:
    ref: str
    subtype: str = ''
    base_font: str = ''
    embedded: bool = False


@dataclass(frozen=True)
class ImageBox:
    x0: float
    x1: float
    top: float
    bottom: float

    @property
    def area(self):
        return max(0.0, self.x1 - self.x0) * max(0.0, self.bottom - self.top)


@dataclass(frozen=True)
class LinkAnnotation:
    uri: str
    x0: float
    x1: float
    top: float
    bottom: float


@dataclass(frozen=True)
class RawPage:
    width: float
    height: float
    rotation: int = 0
    items: tuple = ()          # TextItem, in content-stream order
    images: tuple = ()         # ImageBox
    links: tuple = ()          # LinkAnnotation


@dataclass(frozen=True)
class DocumentMetadata:
    producer: str = ''
    creator: str = ''
    title: str = ''
    author: str = ''
    language: str = ''
    pdf_version: str = ''
    is_encrypted: bool = False
    is_xfa: bool = False
    is_collection: bool = False
    is_tagged: bool = False
    has_acroform: bool = False
    acroform_field_count: int = 0


@dataclass(frozen=True)
class RawExtraction:
    file_name: str = ''
    file_size: int = 0
    magic_bytes_ok: bool = True
    page_count: int = 0
    truncated: bool = False
    pages: tuple = ()
    fonts: tuple = ()
    metadata: DocumentMetadata = field(default_factory=DocumentMetadata)
    # False when the reader could not give per-character geometry at all. Checks
    # that need it skip('no-operators') rather than asserting from nothing.
    operators_available: bool = True
    # Text recovered by a second reader when the geometry reader came back with
    # implausibly little. Carries the document's words when its coordinates are
    # unreadable, so text checks still run against the real thing.
    fallback_text: str = ''
    # The same text, split per page, so line-based reading keeps its page
    # attribution — "is the contact block on page one" is still a real question.
    fallback_page_texts: tuple = ()
    # True when the two readers disagreed badly enough that fallback_text is in
    # play. Surfaced in the report: a score built on a fraction of a document is
    # worse than no score, and the reader should know which happened.
    degraded_extraction: bool = False
    # (geometry reader chars, fallback reader chars) — the evidence behind
    # degraded_extraction, so the finding can quote real numbers.
    extraction_counts: tuple = (0, 0)


# --------------------------------------------------------------------------- #
# Layer 2 — geometry derived purely from layer 1
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class TextLine:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    font_size: float           # modal size across the line's spans
    font_ref: str              # dominant font ref
    # Average position of this line's spans in the content stream. This is what
    # makes inversion_ratio computable, and it is why chars must never be sorted
    # before their index is recorded.
    mean_stream_index: float
    page_index: int = 0
    spans: tuple = ()          # the TextItems it was built from


@dataclass(frozen=True)
class Gutter:
    x: float
    width: float
    coverage: float            # share of text-bearing height the band stays clear
    split_ratio: float         # [0, 0.5] — lighter side's share of spans


@dataclass(frozen=True)
class PageGeometry:
    index: int
    width: float
    height: float
    rotation: int
    lines: tuple = ()
    # Share of adjacent line pairs whose stream order disagrees with geometric
    # order, in [0,1]. A clean single-column page threads at ~0. This is *the*
    # reading-order signal — the metric that most directly predicts "the ATS
    # read my resume as word soup".
    inversion_ratio: float = 0.0
    gutter: Gutter = None
    margins: tuple = (0.0, 0.0, 0.0, 0.0)   # left, top, right, bottom
    text_area_ratio: float = 0.0
    image_coverage: float = 0.0
    char_count: int = 0
    word_count: int = 0


@dataclass(frozen=True)
class ExtractedDocument:
    raw: RawExtraction
    pages: tuple = ()
    full_text: str = ''        # geometric reading order, blank line between pages
    char_count: int = 0
    word_count: int = 0
    modal_font_size: float = 0.0
    modal_font_ref: str = ''
    distinct_font_refs: int = 0

    @property
    def first_page_lines(self):
        return self.pages[0].lines if self.pages else ()

    @property
    def lines(self):
        return tuple(line for page in self.pages for line in page.lines)
