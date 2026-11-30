"""
ATS-friendly PDF generator for tailored resumes and cover letters.

Renders the same markdown parsed for on-screen display (resume_render.py)
through an HTML + CSS template, then prints it with WeasyPrint. This keeps
one markdown parser for both the web preview and the PDF, and gets real
CSS typography (letter-spacing, hanging indents)
instead of hand-built ReportLab flowables.
"""
import os

from weasyprint import HTML

from .resume_render import render_cover_letter_html, render_resume_html
from .resume_templates import build_css, has_custom_template, preview_screen_css

_STYLES_DIR = os.path.join(os.path.dirname(__file__), 'pdf_styles')


def _read_css(filename):
    with open(os.path.join(_STYLES_DIR, filename)) as f:
        return f.read()


def _document_html(body_html, css, title):
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>{css}</style>
</head>
<body>
{body_html}
</body>
</html>"""


def _render_pdf(body_html, css, output_path, title):
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    HTML(string=_document_html(body_html, css, title)).write_pdf(output_path)
    return output_path


def _resume_document(resume_content, template_settings):
    rich = has_custom_template(template_settings)
    return _document_html(
        render_resume_html(resume_content, rich=rich), build_css(template_settings), 'Tailored Resume',
    )


def count_resume_pages(resume_content: str, template_settings=None) -> int:
    """Pages the resume would print to, using the same HTML and CSS as generate_ats_resume_pdf()."""
    return len(HTML(string=_resume_document(resume_content, template_settings)).render().pages)


def generate_ats_resume_pdf(resume_content: str, output_path: str, template_settings=None):
    """Print the resume; `template_settings` None (or classic) keeps the original look."""
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    HTML(string=_resume_document(resume_content, template_settings)).write_pdf(output_path)
    return output_path


def preview_resume(resume_content: str, template_settings=None):
    """(html, page_count) for the editor's live preview, from the exact print pipeline."""
    document = _resume_document(resume_content, template_settings)
    pages = len(HTML(string=document).render().pages)
    screen = f'<style>{preview_screen_css(template_settings)}</style></head>'
    return document.replace('</head>', screen, 1), pages


def generate_cover_letter_pdf(content: str, output_path: str, job_title: str = '', company: str = '', *, include_header=True):
    body_html = render_cover_letter_html(content, job_title=job_title, company=company, include_header=include_header)
    css = _read_css('cover_letter.css')
    return _render_pdf(body_html, css, output_path, 'Cover Letter')
