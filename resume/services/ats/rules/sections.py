"""Section checks — pure text. Every one guards on no-text, then not-english."""
from ..results import pass_, skip
from ..thresholds import (
    FEW_SECTION_HEADINGS, HEADINGS_DISTINGUISHED_SHARE, VERY_SHORT_DOCUMENT_WORDS,
)
from .helpers import guard, needs_english, needs_text, needs_visual_lines, verdict


def no_experience_section(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    found = context.semantics.sections_found
    # Volunteer and project history stand in for employment often enough that
    # firing a 60-cap blocker on their presence would be wrong.
    if found & {'experience', 'volunteer', 'projects'}:
        return pass_()
    return verdict(True, 'no experience, volunteering or projects heading found')


def no_recognized_headings(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    return verdict(not context.semantics.sections_found, 'no standard headings recognised')


def few_section_headings(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    count = len(context.semantics.sections_found)
    if count == 0:
        # NO_RECOGNIZED_HEADINGS owns the zero case; charging both would punish
        # one problem twice.
        return skip('not-applicable')
    return verdict(count < FEW_SECTION_HEADINGS, f'{count} section heading recognised')


def no_education_section(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    return verdict('education' not in context.semantics.sections_found,
                   'no education heading found')


def no_skills_section(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    return verdict('skills' not in context.semantics.sections_found,
                   'no skills heading found')


def headings_not_distinguished(context):
    outcome = guard(context, needs_text, needs_english, needs_visual_lines)
    if outcome:
        return outcome
    headings = context.semantics.headings
    if not headings:
        return skip('not-applicable')
    standing_out = sum(1 for heading in headings if heading.distinguished)
    share = standing_out / len(headings)
    return verdict(share < HEADINGS_DISTINGUISHED_SHARE,
                   f'{standing_out} of {len(headings)} headings stand out from body text')


def very_short_document(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    count = context.document.word_count
    return verdict(count < VERY_SHORT_DOCUMENT_WORDS, f'{count} words')


def no_bullet_points(context):
    outcome = guard(context, needs_text, needs_visual_lines)
    if outcome:
        return outcome
    return verdict(not context.semantics.bullets, 'no bullet lines found')


def no_role_lines(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    return verdict(not context.semantics.role_lines,
                   'no "Title, Company" or "Company — Location" shaped lines found')


def no_summary_section(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    return verdict('summary' not in context.semantics.sections_found,
                   'no summary or profile heading found')


CHECKS = {
    'NO_EXPERIENCE_SECTION': no_experience_section,
    'NO_RECOGNIZED_HEADINGS': no_recognized_headings,
    'FEW_SECTION_HEADINGS': few_section_headings,
    'NO_EDUCATION_SECTION': no_education_section,
    'NO_SKILLS_SECTION': no_skills_section,
    'HEADINGS_NOT_DISTINGUISHED': headings_not_distinguished,
    'VERY_SHORT_DOCUMENT': very_short_document,
    'NO_BULLET_POINTS': no_bullet_points,
    'NO_ROLE_LINES': no_role_lines,
    'NO_SUMMARY_SECTION': no_summary_section,
}
