"""
Extract plain text from a PDF resume for use in QuickResume.

Uses pypdf for text extraction. The output is raw text — the user
should review and clean it up in the edit form before saving.
"""
import re


def parse_pdf(file_obj) -> str:
    """
    Accept a file-like object or path to a PDF.
    Returns extracted plain text, one page separated by a blank line.
    """
    from pypdf import PdfReader

    reader = PdfReader(file_obj)
    pages = []
    for page in reader.pages:
        text = page.extract_text() or ''
        text = text.strip()
        if text:
            pages.append(text)

    return '\n\n'.join(pages)


def guess_resume_name_from_pdf(file_name: str, text: str = '') -> str:
    """
    Try to extract a name from the first non-empty line of the PDF text,
    falling back to the filename stem.
    """
    if text:
        for line in text.splitlines():
            line = line.strip()
            # A name is typically short and on the first line
            if line and len(line) < 80:
                return line
    base = re.sub(r'[_\-]+', ' ', file_name.rsplit('.', 1)[0]).strip()
    return base or 'Imported Resume'
