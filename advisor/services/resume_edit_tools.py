"""Advisor-chat tools for master resume edits. Proposals only: the owner approves them in the app."""
from resume.models import MasterResume

from . import resume_edits

GET_MASTER_RESUME_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'get_master_resume',
        'description': (
            'Fetch the full text of one of the candidate\'s master resumes by id (omit the id to list '
            'them). Call this before proposing any edit so your "find" text is exact.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {'master_resume_id': {'type': 'integer', 'description': 'Omit to list master resumes.'}},
        },
    },
}

PROPOSE_MASTER_RESUME_EDIT_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'propose_master_resume_edit',
        'description': (
            'Propose edits to a master resume. This does NOT change it: the candidate reviews and approves '
            'each proposal on the Resume edits page, so tell them it is waiting there. Only call this when '
            'the user asks for a change to their resume. Each "find" must be an exact excerpt that occurs '
            'once; never invent experience, employers, dates or metrics.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'master_resume_id': {'type': 'integer'},
                'edits': {'type': 'array', 'items': {
                    'type': 'object',
                    'properties': {'find': {'type': 'string'}, 'replace': {'type': 'string'}},
                    'required': ['find', 'replace'],
                }},
                'rationale': {'type': 'string', 'description': 'Why, in a sentence or two.'},
            },
            'required': ['master_resume_id', 'edits'],
        },
    },
}

TOOL_SCHEMAS = [GET_MASTER_RESUME_SCHEMA, PROPOSE_MASTER_RESUME_EDIT_SCHEMA]


def get_master_resume(*, master_resume_id=None, session=None, **_ignored):
    masters = MasterResume.objects.filter(owner=session.owner, is_active=True).order_by('pk')
    if master_resume_id is None:
        return {'master_resumes': [{'id': m.pk, 'name': m.name, 'is_default': m.is_default} for m in masters]}
    master = masters.filter(pk=master_resume_id).first()
    if master is None:
        return {'error': 'No matching master resume.'}
    return {'id': master.pk, 'name': master.name, 'content': master.content}


def propose_master_resume_edit(*, master_resume_id=None, edits=None, rationale='', session=None, **_ignored):
    try:
        proposal = resume_edits.propose(session.owner, master_resume_id, edits, rationale, 'Advisor chat')
    except resume_edits.EditError as exc:
        return {'error': str(exc)}
    return {'status': 'pending', 'proposal_id': proposal.pk,
            'message': 'Saved for the candidate to review on the Resume edits page. Nothing has changed yet.'}


HANDLERS = {
    'get_master_resume': get_master_resume,
    'propose_master_resume_edit': propose_master_resume_edit,
}
