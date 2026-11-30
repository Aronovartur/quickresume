"""OpenAPI 3.1 schema for the harness API, importable as a ChatGPT Action."""
from .models import Application

_STAGES = [value for value, _ in Application.STAGE_CHOICES]

_RESUME = {
    'type': 'object', 'nullable': True,
    'properties': {
        'id': {'type': 'integer'}, 'revision': {'type': 'integer'},
        'content': {'type': 'string', 'description': 'Tailored resume text (detail views only).'},
        'ats_score': {'type': 'integer', 'nullable': True},
        'qa_status': {'type': 'string'},
        'has_pdf': {'type': 'boolean'},
        'pdf_url': {'type': 'string', 'nullable': True},
    },
}
_APPLICATION = {
    'type': 'object',
    'properties': {
        'id': {'type': 'integer'}, 'title': {'type': 'string'}, 'company': {'type': 'string'},
        'url': {'type': 'string'}, 'stage': {'type': 'string', 'enum': _STAGES},
        'stage_display': {'type': 'string'}, 'stage_changed_at': {'type': 'string'},
        'master_resume_id': {'type': 'integer', 'nullable': True},
        'generation_status': {
            'type': 'string', 'enum': ['idle', 'queued', 'generating', 'failed', 'cancelled'],
            'description': 'idle with a non-null resume means generation finished.',
        },
        'generation_error': {'type': 'string'},
        'resume': _RESUME,
        'job_description': {'type': 'string', 'description': 'Detail views only.'},
        'notes': {'type': 'array', 'items': {'type': 'object'}},
        'created': {'type': 'boolean'},
    },
}


def _ok(schema, description='OK'):
    return {'description': description, 'content': {'application/json': {'schema': schema}}}


def _body(properties, required=()):
    return {'required': True, 'content': {'application/json': {'schema': {
        'type': 'object', 'properties': properties, 'required': list(required),
    }}}}


_ID = [{'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}]


def build_spec(server_url):
    return {
        'openapi': '3.1.0',
        'info': {
            'title': 'QuickResume Harness API',
            'version': '1.0.0',
            'description': (
                'Send a job description to create an application for the key owner; QuickResume '
                'tailors a resume from their master resume in the background. Poll the application '
                'until generation_status is "idle" and resume is non-null, then read resume.content. '
                'Move the application through stages as the user progresses.'
            ),
        },
        'servers': [{'url': server_url}],
        'components': {'securitySchemes': {
            'ApiKey': {'type': 'apiKey', 'in': 'header', 'name': 'X-API-Key'},
        }},
        'security': [{'ApiKey': []}],
        'paths': {
            '/api/v1/me': {'get': {
                'operationId': 'whoAmI', 'summary': 'Identify the key owner and list valid stages.',
                'responses': {'200': _ok({'type': 'object'})}}},
            '/api/v1/master-resumes': {'get': {
                'operationId': 'listMasterResumes', 'summary': "List the user's master resumes.",
                'responses': {'200': _ok({'type': 'object'})}}},
            '/api/v1/applications': {
                'get': {
                    'operationId': 'listApplications', 'summary': 'List applications, optionally by stage.',
                    'parameters': [{'name': 'stage', 'in': 'query', 'schema': {'type': 'string', 'enum': _STAGES}}],
                    'responses': {'200': _ok({'type': 'object', 'properties': {
                        'applications': {'type': 'array', 'items': _APPLICATION}}})}},
                'post': {
                    'operationId': 'createApplication',
                    'summary': 'Create an application from a job description and queue resume tailoring.',
                    'requestBody': _body({
                        'title': {'type': 'string'}, 'company': {'type': 'string'},
                        'url': {'type': 'string', 'description': 'Posting URL; re-sending the same URL returns the existing application.'},
                        'job_description': {'type': 'string', 'description': 'Full job description text.'},
                        'stage': {'type': 'string', 'enum': _STAGES, 'default': 'saved'},
                        'generate_resume': {'type': 'boolean', 'default': True},
                        'master_resume_id': {'type': 'integer', 'description': "Defaults to the user's default master resume."},
                    }, required=['job_description']),
                    'responses': {'201': _ok(_APPLICATION, 'Created'), '200': _ok(_APPLICATION, 'Already existed')}},
            },
            '/api/v1/applications/{id}': {'get': {
                'operationId': 'getApplication',
                'summary': 'Get an application with its job description, notes and latest tailored resume text.',
                'parameters': _ID, 'responses': {'200': _ok(_APPLICATION)}}},
            '/api/v1/applications/{id}/stage': {'post': {
                'operationId': 'setApplicationStage', 'summary': 'Move an application to a stage.',
                'parameters': _ID,
                'requestBody': _body({'stage': {'type': 'string', 'enum': _STAGES},
                                      'reason': {'type': 'string'}}, required=['stage']),
                'responses': {'200': _ok({'type': 'object'})}}},
            '/api/v1/applications/{id}/generate': {'post': {
                'operationId': 'regenerateResume', 'summary': 'Queue (re)generation of the tailored resume.',
                'parameters': _ID,
                'requestBody': _body({'master_resume_id': {'type': 'integer'}}),
                'responses': {'202': _ok({'type': 'object'}, 'Queued')}}},
            '/api/v1/applications/{id}/notes': {'post': {
                'operationId': 'addApplicationNote', 'summary': 'Add a log note to an application.',
                'parameters': _ID,
                'requestBody': _body({'content': {'type': 'string'}}, required=['content']),
                'responses': {'201': _ok({'type': 'object'})}}},
        },
    }
