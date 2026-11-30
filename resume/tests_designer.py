import json

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from weasyprint import HTML

from resume.models import Application, JobDescription, TailoredResume
from resume.services.pdf_generator import count_resume_pages, generate_ats_resume_pdf, preview_resume
from resume.services.resume_render import render_resume_html
from resume.services.resume_structure import parse_resume, serialize_resume
from resume.services.resume_templates import (
    CLASSIC, TEMPLATE_IDS, build_css, has_custom_template, normalize_settings,
)

SAMPLE = """Jordan Avery
jordan@example.com | Toronto, ON

## SUMMARY
Platform engineer with **nine years** of experience.

## EXPERIENCE

### Meridian Systems | Staff Engineer
@@ Toronto, ON | Feb 2022 - Present
%% Python, Kubernetes
- Rebuilt the deployment pipeline, cutting release time from 40 to 6 minutes.
- **Mentoring:** coached six engineers.

### Halcyon Data | Senior Engineer
@@ Remote | Aug 2018 - Jan 2022
- Designed the ingestion service.

## SKILLS
- Python, Go, Terraform
- Kubernetes
"""


class StructureTests(SimpleTestCase):
    def test_round_trip_is_stable(self):
        once = serialize_resume(parse_resume(SAMPLE))
        self.assertEqual(serialize_resume(parse_resume(once)), once)

    def test_round_trip_preserves_every_line(self):
        out = serialize_resume(parse_resume(SAMPLE))
        original = [l for l in SAMPLE.splitlines() if l.strip()]
        self.assertEqual([l for l in out.splitlines() if l.strip()], original)

    def test_parses_roles_and_loose_bullets(self):
        structure = parse_resume(SAMPLE)
        self.assertEqual(structure['header'], ['Jordan Avery', 'jordan@example.com | Toronto, ON'])
        experience = structure['sections'][1]['entries']
        self.assertEqual(experience[0]['title'], 'Meridian Systems | Staff Engineer')
        self.assertEqual(experience[0]['tools'], 'Python, Kubernetes')
        self.assertEqual(len(experience[0]['items']), 2)
        self.assertEqual([e['type'] for e in structure['sections'][2]['entries']], ['bullet', 'bullet'])

    def test_unmarked_tools_line_is_recognized(self):
        content = '## EXP\n\n### Co | Role\n@@ X | 2020\n- did a thing\n*Tools used: Python*\n'
        role = parse_resume(content)['sections'][0]['entries'][0]
        self.assertEqual(role['tools'], 'Python')
        self.assertIn('%% Python', serialize_resume(parse_resume(content)))

    def test_newlines_in_a_field_cannot_forge_markers(self):
        structure = {'header': ['Name'], 'sections': [{'title': 'EXP\n## EVIL', 'entries': [
            {'type': 'role', 'title': 'Co | R\n### Fake', 'meta': 'a\n@@ b', 'tools': '', 'items': [
                {'kind': 'bullet', 'text': 'x\n- y'}]}]}]}
        out = serialize_resume(structure)
        self.assertEqual(sum(1 for l in out.splitlines() if l.startswith('## ')), 1)
        self.assertEqual(sum(1 for l in out.splitlines() if l.startswith('### ')), 1)
        self.assertEqual(sum(1 for l in out.splitlines() if l.startswith('@@ ')), 1)

    def test_empty_titles_are_dropped(self):
        out = serialize_resume({'header': ['N'], 'sections': [{'title': '  ', 'entries': []}]})
        self.assertEqual(out, 'N\n')


class SettingsTests(SimpleTestCase):
    def test_garbage_is_clamped(self):
        s = normalize_settings({'template': 'nope', 'page_size': 'x', 'margin_top': 999, 'margin_left': -4,
                                'font_size': 'big', 'line_height': 99, 'accent': 'pink', 'header_font': 'comic'})
        self.assertEqual(s['template'], 'swiss-single')
        self.assertEqual(s['page_size'], 'LETTER')
        self.assertEqual((s['margin_top'], s['margin_left']), (25, 5))
        self.assertEqual((s['font_size'], s['line_height']), (3, 5))
        self.assertEqual((s['accent'], s['header_font']), ('blue', 'serif'))

    def test_template_font_presets(self):
        self.assertEqual(normalize_settings({'template': 'latex'})['body_font'], 'serif')
        self.assertEqual(normalize_settings({'template': 'latex', 'body_font': 'mono'})['body_font'], 'mono')

    def test_no_settings_or_classic_means_original_stylesheet(self):
        original = build_css(None)
        self.assertEqual(build_css({}), original)
        self.assertEqual(build_css({'template': CLASSIC}), original)
        self.assertFalse(has_custom_template({'template': CLASSIC}))
        self.assertFalse(has_custom_template(None))

    def test_page_size_and_margins_reach_the_stylesheet(self):
        css = build_css({'template': 'modern', 'page_size': 'A4', 'margin_top': 8, 'margin_left': 20})
        self.assertIn('size: A4', css)
        self.assertIn('margin: 8mm 14mm 12mm 20mm', css)

    def test_default_output_is_unchanged_by_rich_mode_off(self):
        html = render_resume_html(SAMPLE)
        self.assertNotIn('class="rr-co"', html)
        self.assertIn('<div class="rr-role-meta">Toronto, ON | Feb 2022 - Present</div>', html)

    def test_rich_mode_keeps_text_and_order(self):
        plain = HTML(string=render_resume_html(SAMPLE)).render()
        rich = render_resume_html(SAMPLE, rich=True)
        self.assertIn('<span class="rr-dates">Feb 2022 - Present</span>', rich)
        text = lambda h: ' '.join(__import__('re').sub(r'<[^>]+>', ' ', h).split())
        self.assertEqual(text(rich), text(render_resume_html(SAMPLE)))
        self.assertTrue(plain.pages)


class TemplateRenderTests(SimpleTestCase):
    def test_every_template_prints(self):
        for template in TEMPLATE_IDS:
            with self.subTest(template=template):
                self.assertGreaterEqual(count_resume_pages(SAMPLE, {'template': template}), 1)

    def test_pdf_text_matches_across_templates(self):
        import tempfile, os
        from pypdf import PdfReader
        words = lambda p: PdfReader(p).pages[0].extract_text().split()
        with tempfile.TemporaryDirectory() as d:
            baseline = None
            for template in TEMPLATE_IDS:
                path = os.path.join(d, f'{template}.pdf')
                generate_ats_resume_pdf(SAMPLE, path, {'template': template})
                extracted = ' '.join(words(path))
                self.assertIn('Rebuilt the deployment pipeline', extracted, template)
                self.assertIn('Feb 2022', extracted, template)
                self.assertIn('Python, Kubernetes', extracted.replace('Tools used:', '').replace('  ', ' '), template)

    def test_preview_reports_pages(self):
        html, pages = preview_resume(SAMPLE, {'template': 'modern'})
        self.assertIn('Jordan Avery', html)
        self.assertIn('@media screen', html)
        self.assertEqual(pages, 1)


class DesignerViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('candidate')
        self.other = User.objects.create_user('other')
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='Job')
        app = Application.objects.create(owner=self.user, job_description=jd)
        self.resume = TailoredResume.objects.create(owner=self.user, application=app, content=SAMPLE,
                                                    model_used='test/model')
        self.client.force_login(self.user)

    def post(self, name, data, user=None):
        return self.client.post(reverse(name, args=[self.resume.pk]), json.dumps(data),
                                content_type='application/json')

    def body(self, **extra):
        data = {'structure': parse_resume(SAMPLE), 'settings': {'template': 'latex'},
                'version': self.resume.revision_number}
        data.update(extra)
        return data

    def test_page_loads_with_classic_selected_for_untouched_resume(self):
        response = self.client.get(reverse('resume_designer', args=[self.resume.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['state']['settings']['template'], CLASSIC)

    def test_other_users_cannot_open_preview_or_save(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse('resume_designer', args=[self.resume.pk])).status_code, 404)
        self.assertEqual(self.post('resume_designer_preview', self.body()).status_code, 404)
        self.assertEqual(self.post('resume_designer_save', self.body()).status_code, 404)

    def test_preview_renders_html_and_pages(self):
        data = self.post('resume_designer_preview', self.body()).json()
        self.assertEqual(data['pages'], 1)
        self.assertIn('Meridian Systems', data['html'])

    def test_preview_rejects_malformed_body(self):
        response = self.client.post(reverse('resume_designer_preview', args=[self.resume.pk]), 'nope',
                                    content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_save_stores_content_revision_and_settings(self):
        body = self.body()
        body['structure']['sections'][0]['entries'][0]['text'] = 'Edited summary.'
        response = self.post('resume_designer_save', body)
        self.assertEqual(response.status_code, 200)
        self.resume.refresh_from_db()
        self.assertIn('Edited summary.', self.resume.content)
        self.assertEqual(self.resume.revision_number, 2)
        self.assertEqual(self.resume.template_settings['template'], 'latex')
        self.assertEqual(self.resume.revisions.get(number=2).origin, 'designer')

    def test_formatting_only_save_does_not_add_a_revision(self):
        response = self.post('resume_designer_save', self.body())
        self.assertEqual(response.status_code, 200)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.revision_number, 1)
        self.assertEqual(self.resume.template_settings['template'], 'latex')

    def test_stale_version_is_refused_and_nothing_changes(self):
        body = self.body(version=99)
        body['structure']['header'] = ['Someone Else']
        response = self.post('resume_designer_save', body)
        self.assertEqual(response.status_code, 409)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, SAMPLE)
        self.assertEqual(self.resume.template_settings, {})

    def test_empty_resume_is_refused(self):
        response = self.post('resume_designer_save', self.body(structure={'header': [], 'sections': []}))
        self.assertEqual(response.status_code, 400)
