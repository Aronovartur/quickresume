"""
ATS-friendly PDF generator for tailored resumes using ReportLab.
"""
import os
import re

from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.enums import TA_LEFT, TA_CENTER
from reportlab.lib import colors
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, HRFlowable, KeepTogether
)
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont


def _is_section_header(line):
    """
    Returns True if this line looks like an ALL CAPS section header.
    Must be mostly uppercase, at least 3 chars, no bullet prefix.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith('-'):
        return False
    # Remove punctuation and spaces to check uppercase ratio
    alpha_chars = re.sub(r'[^a-zA-Z]', '', stripped)
    if len(alpha_chars) < 3:
        return False
    upper_ratio = sum(1 for c in alpha_chars if c.isupper()) / len(alpha_chars)
    return upper_ratio >= 0.80 and len(stripped) <= 60


def _parse_markdown_to_reportlab(text):
    """
    Escapes HTML entities and converts basic Markdown (**bold**, *italics*, # headers)
    into ReportLab-compatible HTML tags (<b>, <i>).
    """
    safe = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    safe = re.sub(r'^#+\s*', '', safe)
    safe = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', safe)
    safe = re.sub(r'\*(.*?)\*', r'<i>\1</i>', safe)
    return safe


def _is_bullet(line):
    stripped = line.strip()
    return stripped.startswith('- ') or stripped.startswith('• ') or stripped.startswith('* ')


def _is_contact_line(line):
    """Heuristic: contact lines contain | or @ or phone-like patterns."""
    return '|' in line or '@' in line or re.search(r'\d{3}[-.\s]\d{3}', line)


def generate_ats_resume_pdf(resume_content: str, output_path: str):
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    styles = {
        'name': ParagraphStyle(
            'ResumeName',
            fontName='Helvetica-Bold',
            fontSize=18,
            leading=22,
            textColor=colors.HexColor('#1a1a1a'),
            alignment=TA_LEFT,
            spaceAfter=4,
        ),
        'contact': ParagraphStyle(
            'ResumeContact',
            fontName='Helvetica',
            fontSize=10,
            leading=14,
            textColor=colors.HexColor('#444444'),
            alignment=TA_LEFT,
            spaceAfter=2,
        ),
        'section_header': ParagraphStyle(
            'ResumeSectionHeader',
            fontName='Helvetica-Bold',
            fontSize=12,
            leading=16,
            textColor=colors.HexColor('#1a1a1a'),
            spaceBefore=12,
            spaceAfter=2,
        ),
        'body': ParagraphStyle(
            'ResumeBody',
            fontName='Helvetica',
            fontSize=10,
            leading=14,
            textColor=colors.HexColor('#2a2a2a'),
            spaceAfter=2,
        ),
        'bullet': ParagraphStyle(
            'ResumeBullet',
            fontName='Helvetica',
            fontSize=10,
            leading=14,
            textColor=colors.HexColor('#2a2a2a'),
            leftIndent=16,
            firstLineIndent=-10,
            spaceAfter=2,
        ),
        'subheading': ParagraphStyle(
            'ResumeSubheading',
            fontName='Helvetica-Bold',
            fontSize=10,
            leading=14,
            textColor=colors.HexColor('#2a2a2a'),
            spaceAfter=1,
        ),
        'role_meta': ParagraphStyle(
            'RoleMeta',
            fontName='Helvetica-Oblique',
            fontSize=9,
            leading=12,
            textColor=colors.HexColor('#555555'),
            spaceAfter=4,
        )
    }

    doc = SimpleDocTemplate(
        output_path,
        pagesize=letter,
        leftMargin=1 * inch,
        rightMargin=1 * inch,
        topMargin=1 * inch,
        bottomMargin=1 * inch,
        title='Tailored Resume',
        author='QuickResume',
    )

    story = []
    lines = resume_content.split('\n')

    # Header block: everything before the first '## '
    first_section = next(
        (i for i, l in enumerate(lines) if l.lstrip().startswith('## ')),
        len(lines)
    )
    header_lines = [l for l in lines[:first_section] if l.strip()]
    body_lines = lines[first_section:]

    # --- Render header (name + contact) ---
    if header_lines:
        name = _parse_markdown_to_reportlab(header_lines[0].strip())
        story.append(Paragraph(name, styles['name']))
        for line in header_lines[1:]:
            story.append(Paragraph(
                _parse_markdown_to_reportlab(line.strip()),
                styles['contact']
            ))
        story.append(HRFlowable(
            width="100%", thickness=1.5,
            color=colors.HexColor('#333333'),
            spaceBefore=6, spaceAfter=0,
        ))

    # --- Render body with explicit markers ---
    i = 0
    while i < len(body_lines):
        line = body_lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Section header
        if stripped.startswith('## '):
            text = stripped[3:].strip()
            story.append(Spacer(1, 4))
            story.append(Paragraph(text, styles['section_header']))
            story.append(HRFlowable(
                width="100%", thickness=0.5,
                color=colors.HexColor('#888888'),
                spaceBefore=2, spaceAfter=4,
            ))
            i += 1
            continue

        # Role block: ### header + optional @@ meta + bullets, kept together
        if stripped.startswith('### '):
            block = []
            role_title = stripped[4:].strip()
            block.append(Paragraph(
                _parse_markdown_to_reportlab(role_title),
                styles['subheading']
            ))
            i += 1

            # Optional meta line
            if i < len(body_lines) and body_lines[i].strip().startswith('@@ '):
                meta = body_lines[i].strip()[3:].strip()
                block.append(Paragraph(
                    _parse_markdown_to_reportlab(meta),
                    styles['role_meta']
                ))
                i += 1

            # Collect bullets that immediately follow
            while i < len(body_lines):
                nxt = body_lines[i].strip()
                if not nxt:
                    i += 1
                    break
                if nxt.startswith('### ') or nxt.startswith('## '):
                    break
                if _is_bullet(nxt):
                    bullet_text = re.sub(r'^[-•*]\s*', '', nxt)
                    block.append(Paragraph(
                        f'\u2022 {_parse_markdown_to_reportlab(bullet_text)}',
                        styles['bullet']
                    ))
                else:
                    block.append(Paragraph(
                        _parse_markdown_to_reportlab(nxt),
                        styles['body']
                    ))
                i += 1

            # KeepTogether keeps the role title + meta + first 2-3 bullets on the same page
            # Wrap just the header portion to avoid orphaned titles
            if len(block) > 3:
                story.append(KeepTogether(block[:3]))
                for p in block[3:]:
                    story.append(p)
            else:
                story.append(KeepTogether(block))
            continue

        # Bullets outside a role block (e.g., skills section)
        if _is_bullet(stripped):
            bullet_text = re.sub(r'^[-•*]\s*', '', stripped)
            story.append(Paragraph(
                f'\u2022 {_parse_markdown_to_reportlab(bullet_text)}',
                styles['bullet']
            ))
            i += 1
            continue

        # Plain paragraph
        story.append(Paragraph(
            _parse_markdown_to_reportlab(stripped),
            styles['body']
        ))
        i += 1

    doc.build(story)
    return output_path


def generate_cover_letter_pdf(content: str, output_path: str, job_title: str = '', company: str = ''):
    """
    Generate a clean business-letter PDF for a cover letter.
    Content is plain paragraphs separated by blank lines.
    """
    import datetime
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    styles = {
        'date': ParagraphStyle(
            'CLDate',
            fontName='Helvetica',
            fontSize=10,
            leading=14,
            textColor=colors.HexColor('#444444'),
            spaceAfter=16,
        ),
        'recipient': ParagraphStyle(
            'CLRecipient',
            fontName='Helvetica',
            fontSize=10,
            leading=15,
            textColor=colors.HexColor('#2a2a2a'),
            spaceAfter=16,
        ),
        'salutation': ParagraphStyle(
            'CLSalutation',
            fontName='Helvetica',
            fontSize=10,
            leading=14,
            textColor=colors.HexColor('#2a2a2a'),
            spaceAfter=12,
        ),
        'body': ParagraphStyle(
            'CLBody',
            fontName='Helvetica',
            fontSize=10,
            leading=16,
            textColor=colors.HexColor('#2a2a2a'),
            spaceAfter=10,
        ),
        'closing': ParagraphStyle(
            'CLClosing',
            fontName='Helvetica',
            fontSize=10,
            leading=16,
            textColor=colors.HexColor('#2a2a2a'),
            spaceBefore=8,
            spaceAfter=4,
        ),
        'subject': ParagraphStyle(
            'CLSubject',
            fontName='Helvetica-Bold',
            fontSize=10,
            leading=14,
            textColor=colors.HexColor('#1a1a1a'),
            spaceAfter=14,
        ),
    }

    doc = SimpleDocTemplate(
        output_path,
        pagesize=letter,
        leftMargin=1.25 * inch,
        rightMargin=1.25 * inch,
        topMargin=1.25 * inch,
        bottomMargin=1.25 * inch,
        title='Cover Letter',
        author='QuickResume',
    )

    story = []

    # Date
    today = datetime.date.today().strftime('%B %d, %Y')
    story.append(Paragraph(today, styles['date']))

    # Recipient block
    recipient_lines = ['Hiring Manager']
    if company:
        recipient_lines.append(company)
    for line in recipient_lines:
        safe = line.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        story.append(Paragraph(safe, styles['recipient']))

    story.append(Spacer(1, 4))

    # RE: subject line
    if job_title or company:
        subject = 'RE: '
        if job_title:
            subject += job_title
        if company and job_title:
            subject += f' — {company}'
        elif company:
            subject += company
        safe = subject.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        story.append(Paragraph(safe, styles['subject']))

    # Parse content — split on blank lines into paragraphs
    raw_paragraphs = re.split(r'\n\s*\n', content.strip())

    in_closing = False
    for para in raw_paragraphs:
        para = para.strip()
        if not para:
            continue

        safe = para.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

        # Detect closing block (Sincerely / Best regards / etc.)
        if re.match(r'^(sincerely|best regards|regards|yours|warm regards|respectfully)', para, re.I):
            in_closing = True

        if in_closing:
            story.append(Paragraph(safe, styles['closing']))
        elif re.match(r'^dear ', para, re.I):
            story.append(Paragraph(safe, styles['salutation']))
        else:
            story.append(Paragraph(safe, styles['body']))

    doc.build(story)
    return output_path
