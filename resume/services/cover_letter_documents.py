"""Packet formats contain only the reviewed letter, without generated header text."""
from io import BytesIO

from docx import Document
from docx.shared import Inches, Pt, RGBColor

from .resume_documents import ResumeBlocks
from .resume_render import render_cover_letter_html


class CoverLetterBlocks(ResumeBlocks):
    TYPES = {'cl-p': 'paragraph', 'cl-salutation': 'salutation', 'cl-closing': 'closing'}

    def handle_starttag(self, tag, attrs):
        if tag == 'br' and self.current:
            self.current['runs'].append(('\n', False, False))
        super().handle_starttag(tag, attrs)


def cover_letter_blocks(content):
    parser = CoverLetterBlocks()
    parser.feed(render_cover_letter_html(content, include_header=False))
    return parser.blocks


def cover_letter_plain_text(blocks):
    return '\n\n'.join(block['text'] for block in blocks) + '\n'


def cover_letter_docx(blocks):
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.top_margin = section.bottom_margin = Inches(1)
    section.left_margin = section.right_margin = Inches(1.15)
    normal = document.styles['Normal']
    normal.font.name = 'Arial'
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor.from_string('1F2430')
    normal.paragraph_format.line_spacing = 1.55
    normal.paragraph_format.space_after = Pt(11)
    normal.paragraph_format.widow_control = True
    document.core_properties.title = 'Cover Letter'
    document.core_properties.author = ''
    document.core_properties.subject = 'Cover Letter'
    for block in blocks:
        paragraph = document.add_paragraph()
        if block['kind'] == 'salutation':
            paragraph.paragraph_format.keep_with_next = True
            paragraph.paragraph_format.space_after = Pt(12)
        elif block['kind'] == 'closing':
            paragraph.paragraph_format.keep_together = True
            paragraph.paragraph_format.space_before = Pt(8)
            paragraph.paragraph_format.space_after = Pt(4)
        for text, bold, italic in block['runs']:
            run = paragraph.add_run(text)
            run.bold, run.italic = bold, italic
    output = BytesIO()
    document.save(output)
    return output.getvalue()
