"""
Single-column resume templates and their formatting settings.

The template designs (swiss-single, modern, latex, clean, vivid-single,
modern-deedy) and the formatting controls (page size, margins, spacing, fonts,
accent colour, compact mode) are adapted from Resume Matcher
(https://github.com/srbhr/Resume-Matcher, Apache-2.0; see NOTICE). They are
re-implemented here as plain CSS for WeasyPrint over the same HTML
resume_render.py already produces, so the web preview, the editor's live
preview and the PDF all go through one renderer.

A resume with no saved settings keeps the original 'classic' look
(pdf_styles/resume.css) untouched. Two-column templates are deliberately not
ported: ATS parsers can read them out of order.
"""
import os

_STYLES_DIR = os.path.join(os.path.dirname(__file__), 'pdf_styles')

CLASSIC = 'classic'

TEMPLATES = (
    (CLASSIC, 'Classic', 'The original QuickResume look: blue section rules, Helvetica.'),
    ('swiss-single', 'Single Column', 'Traditional full-width layout with maximum content density.'),
    ('modern', 'Modern', 'Centered name with an accent underline and accent section headers.'),
    ('latex', 'LaTeX', 'Classic serif academic layout with ruled Title-Case section headers.'),
    ('clean', 'Clean', 'Minimal layout with large, understated grey section headers.'),
    ('vivid-single', 'Vivid', 'Accent-coloured name and headers with accent bullets.'),
    ('modern-deedy', 'Modern Deedy', 'Dense, centered layout with light grey uppercase headings.'),
)
TEMPLATE_IDS = tuple(t[0] for t in TEMPLATES)

# Single-typeface templates seed the fonts they are known for when selected;
# both font controls stay live afterwards.
TEMPLATE_FONT_PRESETS = {
    'latex': {'header_font': 'serif', 'body_font': 'serif'},
    'clean': {'header_font': 'sans-serif', 'body_font': 'sans-serif'},
    'modern-deedy': {'header_font': 'sans-serif', 'body_font': 'sans-serif'},
}

PAGE_SIZES = {'LETTER': 'Letter', 'A4': 'A4'}

# Only fonts the Docker image ships (fonts-liberation, fonts-dejavu-core), so
# the preview, the PDF and the ATS text layer agree on one face.
FONT_STACKS = {
    'serif': '"Liberation Serif", "Times New Roman", Times, "DejaVu Serif", serif',
    'sans-serif': '"Liberation Sans", "Helvetica Neue", Helvetica, Arial, "DejaVu Sans", sans-serif',
    'mono': '"Liberation Mono", "Courier New", "DejaVu Sans Mono", monospace',
}

ACCENTS = {
    'blue': '#1d4ed8',
    'green': '#15803d',
    'orange': '#c2410c',
    'red': '#b91c1c',
}

# Level 1..5 lookups, adapted from Resume Matcher's template-settings.ts and
# converted from screen px/rem to print pt.
_FONT_SIZE_PT = {1: 9.0, 2: 9.7, 3: 10.3, 4: 11.0, 5: 11.7}
_SECTION_GAP_PT = {1: 4.0, 2: 7.0, 3: 10.0, 4: 13.0, 5: 16.0}
_ITEM_GAP_PT = {1: 1.0, 2: 2.0, 3: 3.5, 4: 5.0, 5: 7.0}
_LINE_HEIGHT = {1: 1.15, 2: 1.25, 3: 1.35, 4: 1.45, 5: 1.55}
_NAME_SCALE = {1: 1.5, 2: 1.75, 3: 2.0, 4: 2.25, 5: 2.5}
_SECTION_SCALE = {1: 1.0, 2: 1.1, 3: 1.2, 4: 1.3, 5: 1.4}

COMPACT_SPACING = 0.6
COMPACT_LINE_HEIGHT = 0.92

DEFAULT_SETTINGS = {
    'template': 'swiss-single',
    'page_size': 'LETTER',
    'margin_top': 12, 'margin_bottom': 12, 'margin_left': 14, 'margin_right': 14,
    'section_spacing': 3, 'item_spacing': 2, 'line_height': 3,
    'font_size': 3, 'header_scale': 3,
    'header_font': 'serif', 'body_font': 'sans-serif',
    'accent': 'blue',
    'compact': False,
}

MARGIN_RANGE = (5, 25)


def _level(value, default):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return min(5, max(1, value))


def _margin(value, default):
    try:
        value = int(float(value))
    except (TypeError, ValueError):
        return default
    return min(MARGIN_RANGE[1], max(MARGIN_RANGE[0], value))


def _choice(value, allowed, default):
    return value if value in allowed else default


def _truthy(value):
    return value is True or str(value).lower() in ('1', 'true', 'on', 'yes')


def normalize_settings(raw):
    """Clamp untrusted settings (form posts, stored JSON) to a complete, valid dict."""
    raw = raw if isinstance(raw, dict) else {}
    d = DEFAULT_SETTINGS
    template = _choice(raw.get('template'), TEMPLATE_IDS, d['template'])
    presets = TEMPLATE_FONT_PRESETS.get(template, {})
    return {
        'template': template,
        'page_size': _choice(raw.get('page_size'), PAGE_SIZES, d['page_size']),
        'margin_top': _margin(raw.get('margin_top'), d['margin_top']),
        'margin_bottom': _margin(raw.get('margin_bottom'), d['margin_bottom']),
        'margin_left': _margin(raw.get('margin_left'), d['margin_left']),
        'margin_right': _margin(raw.get('margin_right'), d['margin_right']),
        'section_spacing': _level(raw.get('section_spacing'), d['section_spacing']),
        'item_spacing': _level(raw.get('item_spacing'), d['item_spacing']),
        'line_height': _level(raw.get('line_height'), d['line_height']),
        'font_size': _level(raw.get('font_size'), d['font_size']),
        'header_scale': _level(raw.get('header_scale'), d['header_scale']),
        'header_font': _choice(raw.get('header_font'), FONT_STACKS, presets.get('header_font', d['header_font'])),
        'body_font': _choice(raw.get('body_font'), FONT_STACKS, presets.get('body_font', d['body_font'])),
        'accent': _choice(raw.get('accent'), ACCENTS, d['accent']),
        'compact': _truthy(raw.get('compact', d['compact'])),
    }


def has_custom_template(raw):
    """True when a resume has saved settings that pick a non-classic template."""
    return bool(raw) and isinstance(raw, dict) and raw.get('template') in TEMPLATE_IDS and raw.get('template') != CLASSIC


def _pt(value):
    return f'{value:.2f}pt'.replace('.00pt', 'pt')


def _read(relative):
    with open(os.path.join(_STYLES_DIR, relative)) as f:
        return f.read()


def build_css(raw):
    """The full stylesheet for a resume's settings; classic returns resume.css as-is."""
    if not has_custom_template(raw):
        return _read('resume.css')
    s = normalize_settings(raw)
    spacing = COMPACT_SPACING if s['compact'] else 1
    line_height = _LINE_HEIGHT[s['line_height']] * (COMPACT_LINE_HEIGHT if s['compact'] else 1)
    base = _FONT_SIZE_PT[s['font_size']]
    item_gap = _ITEM_GAP_PT[s['item_spacing']] * spacing
    variables = {
        'fs': _pt(base),
        'fs-name': _pt(base * _NAME_SCALE[s['header_scale']]),
        'fs-h2': _pt(base * _SECTION_SCALE[s['header_scale']]),
        'fs-sm': _pt(base * 0.88),
        'fs-xs': _pt(base * 0.8),
        'lh': f'{line_height:.3f}',
        'sec-gap': _pt(_SECTION_GAP_PT[s['section_spacing']] * spacing),
        'item-gap': _pt(item_gap),
        'role-gap': _pt(item_gap * 2),
        'hdr-font': FONT_STACKS[s['header_font']],
        'body-font': FONT_STACKS[s['body_font']],
        'mono-font': FONT_STACKS['mono'],
        'accent': ACCENTS[s['accent']],
    }
    root = ':root {\n' + ''.join(f'  --{k}: {v};\n' for k, v in variables.items()) + '}\n'
    page = (
        f'@page {{ size: {PAGE_SIZES[s["page_size"]]}; '
        f'margin: {s["margin_top"]}mm {s["margin_right"]}mm {s["margin_bottom"]}mm {s["margin_left"]}mm; }}\n'
    )
    return root + page + _read('templates/_base.css') + _read(f'templates/{s["template"]}.css')


def preview_screen_css(raw):
    """Screen-only styling so the editor's preview reads as a sheet of paper."""
    s = normalize_settings(raw)
    width = '210mm' if s['page_size'] == 'A4' else '215.9mm'
    if not has_custom_template(raw):
        pad = '0.65in 0.75in'
    else:
        pad = f'{s["margin_top"]}mm {s["margin_right"]}mm {s["margin_bottom"]}mm {s["margin_left"]}mm'
    return (
        '@media screen { html { background: #e5e7eb; } '
        f'body {{ width: {width}; max-width: 100%; margin: 12px auto; padding: {pad}; '
        'background: #fff; box-shadow: 0 1px 6px rgba(0,0,0,.25); } }'
    )
