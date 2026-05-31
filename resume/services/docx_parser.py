"""
Parse a .docx file into the plain-text format QuickResume expects:
  - ALL CAPS for section headers
  - '-' for bullet/list items
  - blank lines between sections
"""
import re

from docx import Document
from docx.oxml.ns import qn


def _is_heading(paragraph):
    """True for any built-in or custom Heading style."""
    style_name = (paragraph.style.name if paragraph.style else '') or ''
    return style_name.lower().startswith('heading') or style_name.lower() == 'title'


def _is_list_item(paragraph):
    """True when the paragraph is a list item (any bullet/number list style)."""
    style_name = ((paragraph.style.name if paragraph.style else '') or '').lower()
    if 'list' in style_name:
        return True
    # Check for numPr XML element (numbered/bulleted list)
    pPr = paragraph._p.find(qn('w:pPr'))
    if pPr is not None and pPr.find(qn('w:numPr')) is not None:
        return True
    return False


def _paragraph_text(paragraph):
    """Join all runs, preserving a single space between them."""
    return paragraph.text.strip()


def _table_to_text(table):
    """Flatten a table row-by-row, cells separated by ' | '."""
    lines = []
    for row in table.rows:
        cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
        if cells:
            lines.append(' | '.join(cells))
    return lines


def parse_docx(file_obj) -> str:
    """
    Accept a file-like object, path, or already-opened Document.
    Returns a plain-text string formatted for QuickResume.
    """
    doc = file_obj if hasattr(file_obj, 'paragraphs') else Document(file_obj)
    lines = []
    prev_was_section = False

    # Iterate over body children in document order so tables and
    # paragraphs stay interleaved correctly.
    body = doc.element.body
    for child in body:
        tag = child.tag.split('}')[-1]  # strip namespace

        if tag == 'tbl':
            # Find the matching table object
            for table in doc.tables:
                if table._tbl is child:
                    table_lines = _table_to_text(table)
                    if table_lines:
                        lines.extend(table_lines)
                    break
            prev_was_section = False

        elif tag == 'p':
            # Find the matching paragraph object
            for para in doc.paragraphs:
                if para._p is child:
                    text = _paragraph_text(para)
                    if not text:
                        # Keep at most one consecutive blank line
                        if lines and lines[-1] != '':
                            lines.append('')
                        break

                    if _is_heading(para):
                        # Blank line before a new section (unless first)
                        if lines and lines[-1] != '':
                            lines.append('')
                        lines.append(text.upper())
                        lines.append('')
                        prev_was_section = True
                    elif _is_list_item(para):
                        lines.append(f'- {text}')
                        prev_was_section = False
                    else:
                        lines.append(text)
                        prev_was_section = False
                    break

    # Tidy up: collapse multiple blank lines, strip trailing whitespace
    result_lines = []
    for line in lines:
        if line == '' and result_lines and result_lines[-1] == '':
            continue
        result_lines.append(line)

    return '\n'.join(result_lines).strip()


def guess_resume_name(file_name: str, doc: Document = None) -> str:
    """
    Try to pull a name from the first non-empty paragraph of the doc
    (usually the candidate's name), falling back to the filename.
    """
    if doc:
        for para in doc.paragraphs:
            text = para.text.strip()
            if text and len(text) < 80:
                # Looks like a name line
                return text
    base = re.sub(r'[_\-]+', ' ', file_name.rsplit('.', 1)[0]).strip()
    return base or 'Imported Resume'
