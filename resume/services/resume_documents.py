"""Editable Word and form-copy text derived from the existing PDF/preview parser."""
from html.parser import HTMLParser
from io import BytesIO
from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.oxml.ns import qn
from .resume_render import render_resume_html


class ResumeBlocks(HTMLParser):
    TYPES = {'rr-name': 'name', 'rr-contact': 'contact', 'rr-h2': 'heading',
             'rr-role-title': 'role', 'rr-role-meta': 'meta', 'rr-role-tools': 'tools', 'rr-p': 'paragraph'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.stack = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag in ('hr', 'br'):
            return
        self.stack.append(tag)
        kind = self.TYPES.get(dict(attrs).get('class'))
        if tag == 'li':
            kind = 'bullet'
        if kind:
            self.current = {'kind': kind, 'runs': [], 'depth': len(self.stack)}

    def handle_endtag(self, tag):
        if self.current and self.current['depth'] == len(self.stack):
            runs = self.current['runs']
            self.blocks.append({'kind': self.current['kind'], 'runs': runs, 'text': ''.join(run[0] for run in runs)})
            self.current = None
        if self.stack:
            self.stack.pop()

    def handle_data(self, data):
        if self.current:
            # The PDF CSS uppercases section headings; apply it to both new formats.
            if self.current['kind'] == 'heading':
                data = data.upper()
            self.current['runs'].append((data, 'strong' in self.stack, 'em' in self.stack))


def resume_blocks(content):
    parser = ResumeBlocks()
    parser.feed(render_resume_html(content))
    return parser.blocks


def resume_plain_text(blocks):
    return '\n'.join(('- ' if block['kind'] == 'bullet' else '') + block['text'] for block in blocks) + '\n'


def resume_docx(blocks):
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.top_margin = section.bottom_margin = Inches(0.65)
    section.left_margin = section.right_margin = Inches(0.75)
    normal = document.styles['Normal']
    normal.font.name = 'Arial'
    normal.font.size = Pt(11)
    normal.font.color.rgb = RGBColor(0, 0, 0)
    normal.paragraph_format.space_after = Pt(5)
    normal.paragraph_format.line_spacing = 1.12
    normal.paragraph_format.widow_control = True
    for name, size in [('Title', 22), ('Heading 1', 11), ('Heading 2', 11), ('List Bullet', 11)]:
        style = document.styles[name]
        style.font.name = 'Arial'
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.font.underline = False
    for name in ('Title', 'Heading 1', 'Heading 2'):
        document.styles[name].font.bold = True
        document.styles[name].paragraph_format.keep_with_next = True
    # Some bundled Word templates put a decorative border on Title.
    for style in document.styles:
        for border in list(style.element.iter(qn('w:pBdr'))):
            border.getparent().remove(border)
    document.styles['Title'].paragraph_format.space_after = Pt(6)
    document.styles['Title'].paragraph_format.space_before = Pt(0)
    document.core_properties.title = blocks[0]['text'] if blocks else 'Resume'
    document.core_properties.author = ''
    document.core_properties.subject = 'Resume'
    for block in blocks:
        kind = block['kind']
        style = {'name': 'Title', 'heading': 'Heading 1', 'role': 'Heading 2', 'bullet': 'List Bullet'}.get(kind, 'Normal')
        paragraph = document.add_paragraph(style=style)
        if kind == 'heading':
            paragraph.paragraph_format.space_before = Pt(12)
        if kind in ('contact', 'meta', 'tools'):
            paragraph.paragraph_format.space_after = Pt(3)
            paragraph.paragraph_format.keep_with_next = True
        for text, bold, italic in block['runs']:
            run = paragraph.add_run(text)
            if bold:
                run.bold = True
            if italic or kind == 'meta':
                run.italic = True
            if kind in ('contact', 'meta', 'tools'):
                run.font.size = Pt(10)
    output = BytesIO()
    document.save(output)
    return output.getvalue()
