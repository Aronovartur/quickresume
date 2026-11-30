import io
import json
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from resume.models import Application, JobDescription
from surveillance.models import CronJobRun

from .models import InterviewRecording, InterviewTrack
from .services import chunks, queue
from .services.pipeline import drop_bleed, transcribe_recording
from .services.stats import compute_stats
from .services.transcribe import TranscriptionUnavailable


class MediaTestCase(TestCase):
    """Each test gets its own MEDIA_ROOT so audio files never leak between tests."""

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.user = User.objects.create_user('jane', password='pw')
        self.other = User.objects.create_user('mallory', password='pw')

    def recording(self, **kwargs):
        defaults = dict(owner=self.user, title='Acme screen', consent_confirmed=True)
        defaults.update(kwargs)
        return InterviewRecording.objects.create(**defaults)

    @staticmethod
    def blob(data=b'abc', name='chunk.bin'):
        return SimpleUploadedFile(name, data, content_type='application/octet-stream')


# --------------------------------------------------------------------------- stats / pipeline

def seg(speaker, start, end, text):
    return {'speaker': speaker, 'start': start, 'end': end, 'text': text}


class StatsTests(SimpleTestCase):
    TRANSCRIPT = [
        seg('them', 0, 10, 'Tell me about yourself? What brings you here?'),
        seg('you', 10, 40, 'Um, so basically I like building things, you know, and um I led a team.'),
        seg('them', 40, 50, 'Great. How did you handle conflict?'),
    ]

    def test_talk_share_pace_fillers_and_questions(self):
        stats = compute_stats(self.TRANSCRIPT, duration=50)
        self.assertEqual(stats['speakers']['you']['seconds'], 30.0)
        self.assertEqual(stats['speakers']['them']['seconds'], 20.0)
        self.assertEqual(stats['you_talk_share'], 0.6)
        self.assertGreater(stats['you_words_per_minute'], 0)
        self.assertEqual(stats['fillers']['um'], 2)
        self.assertEqual(stats['fillers']['you know'], 1)
        self.assertEqual(stats['fillers']['basically'], 1)
        self.assertTrue(stats['fillers_are_yours'])
        self.assertEqual([q['start'] for q in stats['questions']], [0, 40])

    def test_a_mixed_recording_has_no_talk_share_and_counts_all_fillers(self):
        stats = compute_stats([seg('speaker', 0, 5, 'Um, so, what is your experience?')])
        self.assertNotIn('you_talk_share', stats)
        self.assertFalse(stats['fillers_are_yours'])
        self.assertEqual(stats['fillers'], {'um': 1})
        self.assertEqual(len(stats['questions']), 1)

    def test_empty_transcript(self):
        stats = compute_stats([])
        self.assertEqual(stats['total_words'], 0)
        self.assertEqual(stats['questions'], [])


class BleedTests(SimpleTestCase):
    def test_a_copy_of_their_words_on_your_mic_is_dropped_but_real_crosstalk_is_kept(self):
        theirs = [seg('them', 10, 14, 'We are a series B company building developer tools')]
        yours = [
            seg('you', 10.2, 14.1, 'We are a series B company building developer tools.'),   # speaker bleed
            seg('you', 11, 12, 'Right, that makes sense'),                                    # real, same moment
            seg('you', 30, 33, 'We are a series B company building developer tools'),         # same words, other time
        ]
        kept = drop_bleed(yours, theirs)
        self.assertEqual([s['text'] for s in kept], ['Right, that makes sense', yours[2]['text']])


class PipelineTests(MediaTestCase):
    def _recording_with_tracks(self, *speakers):
        rec = self.recording()
        for speaker in speakers:
            track = InterviewTrack(recording=rec, speaker=speaker)
            track.audio.save(f'{speaker}.webm', SimpleUploadedFile(f'{speaker}.webm', b'x'), save=False)
            track.save()
        return rec

    def test_tracks_are_labelled_merged_by_time_and_progress_is_reported(self):
        rec = self._recording_with_tracks('them', 'you')
        scripts = {
            'them.webm': ([{'start': 0, 'end': 4, 'text': 'Hello there'}, {'start': 20, 'end': 24, 'text': 'And your last role?'}], 'en', 30.0),
            'you.webm': ([{'start': 5, 'end': 9, 'text': 'Hi, thanks for having me'}], 'en', 30.0),
        }
        seen_languages, progress = [], []

        def fake(path, on_progress=None, language=None):
            seen_languages.append(language)
            on_progress(0.5)
            on_progress(1.0)
            return scripts[Path(path).name]

        result = transcribe_recording(rec, progress=progress.append, transcriber=fake)

        self.assertEqual([(s['speaker'], s['start']) for s in result['transcript']],
                         [('them', 0), ('you', 5), ('them', 20)])
        self.assertEqual(result['language'], 'en')
        self.assertEqual(seen_languages, [None, 'en'])  # first detection is reused for the second track
        self.assertEqual(result['duration'], 30.0)
        self.assertEqual(progress, [25, 50, 75, 100])
        self.assertEqual(result['stats']['speakers']['you']['words'], 5)

    def test_a_mixed_track_is_labelled_speaker(self):
        rec = self._recording_with_tracks('mixed')
        result = transcribe_recording(
            rec, transcriber=lambda p, on_progress=None, language=None: ([{'start': 0, 'end': 2, 'text': 'Hi'}], 'en', 2.0),
        )
        self.assertEqual(result['transcript'][0]['speaker'], 'speaker')

    def test_a_recording_without_audio_is_an_error(self):
        with self.assertRaises(ValueError):
            transcribe_recording(self.recording())


# --------------------------------------------------------------------------- chunk storage

class ChunkTests(MediaTestCase):
    def send(self, rec, speaker, seq, data=b'abc', mime='audio/webm;codecs=opus'):
        return chunks.save_chunk(rec, speaker, seq, self.blob(data), mime)

    def test_chunks_are_stitched_in_order_and_the_recording_is_queued(self):
        rec = self.recording()
        for seq, data in [(1, b'BB'), (0, b'AA'), (2, b'CC')]:   # out of order on purpose
            self.send(rec, 'them', seq, data)
        self.send(rec, 'you', 0, b'ME')

        done = chunks.finalize(rec, expected={'them': 3, 'you': 1}, duration=61.5)

        self.assertEqual(done.status, InterviewRecording.STATUS_QUEUED)
        self.assertEqual(done.duration_seconds, 61.5)
        them = done.tracks.get(speaker='them')
        self.assertEqual(Path(them.audio.path).read_bytes(), b'AABBCC')
        self.assertTrue(them.audio.name.endswith('them.webm'))
        self.assertEqual((them.chunk_count, them.bytes), (3, 6))
        self.assertFalse(chunks.recording_chunk_root(rec).exists())  # chunk folders are cleaned up

    def test_resending_a_chunk_replaces_it(self):
        rec = self.recording()
        self.send(rec, 'them', 0, b'old')
        self.send(rec, 'them', 0, b'newer')
        done = chunks.finalize(rec)
        self.assertEqual(Path(done.tracks.get(speaker='them').audio.path).read_bytes(), b'newer')
        self.assertEqual(done.tracks.get(speaker='them').bytes, 5)

    def test_missing_chunks_are_reported_so_the_client_can_resend(self):
        rec = self.recording()
        self.send(rec, 'them', 0)
        self.send(rec, 'them', 2)
        with self.assertRaises(chunks.MissingChunks) as caught:
            chunks.finalize(rec, expected={'them': 3})
        self.assertEqual(caught.exception.missing, {'them': [1]})
        rec.refresh_from_db()
        self.assertEqual(rec.status, InterviewRecording.STATUS_RECORDING)

    def test_force_finishes_with_whatever_arrived(self):
        rec = self.recording()
        self.send(rec, 'them', 0, b'A')
        self.send(rec, 'them', 2, b'C')
        done = chunks.finalize(rec, expected={'them': 3}, force=True)
        self.assertEqual(done.status, InterviewRecording.STATUS_QUEUED)
        self.assertEqual(Path(done.tracks.get().audio.path).read_bytes(), b'AC')

    def test_finishing_twice_is_harmless_and_no_audio_fails_cleanly(self):
        rec = self.recording()
        self.send(rec, 'you', 0)
        chunks.finalize(rec)
        again = chunks.finalize(rec)
        self.assertEqual(again.status, InterviewRecording.STATUS_QUEUED)

        empty = chunks.finalize(self.recording(title='nothing'))
        self.assertEqual(empty.status, InterviewRecording.STATUS_FAILED)
        self.assertIn('No audio', empty.error)

    def test_validation(self):
        rec = self.recording()
        with self.assertRaises(chunks.ChunkError):
            self.send(rec, 'mixed', 0)                         # not a recorder track
        with self.assertRaises(chunks.ChunkError):
            self.send(rec, 'them', chunks.MAX_CHUNK_SEQ + 1)
        with self.assertRaises(chunks.ChunkError):
            self.send(rec, 'them', 0, mime='application/x-evil')
        with patch.object(chunks, 'MAX_CHUNK_BYTES', 2), self.assertRaises(chunks.ChunkError):
            self.send(rec, 'them', 0, b'toolong')
        with patch.object(chunks, 'MAX_TRACK_BYTES', 4):
            self.send(rec, 'them', 0, b'abcd')
            with self.assertRaises(chunks.ChunkError):
                self.send(rec, 'them', 1, b'e')
        done = self.recording(status=InterviewRecording.STATUS_QUEUED)
        with self.assertRaises(chunks.ChunkError):
            self.send(done, 'them', 0)

    def test_the_client_filename_is_never_used_and_paths_stay_inside_media(self):
        rec = self.recording()
        chunks.save_chunk(rec, 'them', 0, self.blob(name='../../etc/passwd'), 'audio/webm')
        chunks.finalize(rec)
        path = Path(rec.tracks.get().audio.path).resolve()
        self.assertTrue(str(path).startswith(str(Path(self.media).resolve())))
        self.assertIn(rec.token.hex, str(path))


# --------------------------------------------------------------------------- views

class ViewTests(MediaTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        patcher = patch('interviews.views.wake_worker')
        self.wake = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch('interviews.services.queue.wake_worker')
        self.queue_wake = patcher.start()
        self.addCleanup(patcher.stop)

    def start_session(self, **extra):
        data = {'title': 'Acme screen', 'consent_confirmed': 'on', 'meeting_url': 'https://meet.google.com/abc-defg-hij'}
        data.update(extra)
        return self.client.post(reverse('interview_start'), data)

    def test_full_browser_flow_start_chunks_finish(self):
        started = self.start_session(consent_note='Recruiter agreed by email')
        self.assertEqual(started.status_code, 200)
        info = started.json()
        rec = InterviewRecording.objects.get(pk=info['id'])
        self.assertEqual((rec.owner, rec.status, rec.source), (self.user, 'recording', 'browser'))
        self.assertTrue(rec.consent_confirmed)
        self.assertEqual(rec.consent_note, 'Recruiter agreed by email')

        for speaker, seq, data in [('them', 0, b'T0'), ('them', 1, b'T1'), ('you', 0, b'Y0')]:
            r = self.client.post(info['chunk_url'], {
                'chunk': self.blob(data), 'seq': seq, 'speaker': speaker, 'mime': 'audio/webm;codecs=opus',
            })
            self.assertEqual(r.status_code, 200, r.content)

        status = self.client.get(reverse('interview_status', args=[rec.pk])).json()
        self.assertEqual(status['status'], 'recording')

        done = self.client.post(
            info['finish_url'], data=json.dumps({'counts': {'them': 2, 'you': 1}, 'duration': 12.0}),
            content_type='application/json',
        )
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json()['detail_url'], info['detail_url'])
        rec.refresh_from_db()
        self.assertEqual((rec.status, rec.duration_seconds), ('queued', 12.0))
        self.wake.assert_called_once()

    def test_finish_reports_missing_chunks_and_force_overrides(self):
        info = self.start_session().json()
        self.client.post(info['chunk_url'], {'chunk': self.blob(), 'seq': 0, 'speaker': 'them', 'mime': 'audio/webm'})
        body = json.dumps({'counts': {'them': 3}, 'duration': 5})
        missing = self.client.post(info['finish_url'], data=body, content_type='application/json')
        self.assertEqual(missing.status_code, 409)
        self.assertEqual(missing.json()['missing'], {'them': [1, 2]})
        forced = self.client.post(
            info['finish_url'], data=json.dumps({'counts': {'them': 3}, 'force': True}), content_type='application/json',
        )
        self.assertEqual(forced.status_code, 200)
        self.assertEqual(InterviewRecording.objects.get(pk=info['id']).status, 'queued')

    def test_start_requires_consent_and_a_title(self):
        bad = self.client.post(reverse('interview_start'), {'title': 'x'})
        self.assertEqual(bad.status_code, 400)
        self.assertIn('consent_confirmed', bad.json()['errors'])
        self.assertEqual(InterviewRecording.objects.count(), 0)
        bad = self.client.post(reverse('interview_start'), {'consent_confirmed': 'on'})
        self.assertIn('title', bad.json()['errors'])

    def test_cannot_link_someone_elses_application(self):
        jd = JobDescription.objects.create(owner=self.other, title='Eng', company='X', content='c')
        theirs = Application.objects.create(owner=self.other, job_description=jd)
        r = self.start_session(application=theirs.pk)
        self.assertEqual(r.status_code, 400)
        self.assertIn('application', r.json()['errors'])

    def test_bad_chunk_requests(self):
        info = self.start_session().json()
        no_file = self.client.post(info['chunk_url'], {'seq': 0, 'speaker': 'them', 'mime': 'audio/webm'})
        self.assertEqual(no_file.status_code, 400)
        bad_seq = self.client.post(info['chunk_url'], {'chunk': self.blob(), 'seq': 'x', 'speaker': 'them', 'mime': 'audio/webm'})
        self.assertEqual(bad_seq.status_code, 400)
        bad_mime = self.client.post(info['chunk_url'], {'chunk': self.blob(), 'seq': 0, 'speaker': 'them', 'mime': 'text/html'})
        self.assertEqual(bad_mime.status_code, 400)

    def test_other_users_get_404_everywhere(self):
        rec = self.recording(status=InterviewRecording.STATUS_READY, transcript=[seg('you', 0, 1, 'hi')])
        track = InterviewTrack(recording=rec, speaker='you')
        track.audio.save('you.webm', SimpleUploadedFile('you.webm', b'abc'), save=False)
        track.save()
        self.client.force_login(self.other)
        gets = [
            reverse('interview_detail', args=[rec.pk]), reverse('interview_status', args=[rec.pk]),
            reverse('interview_audio', args=[rec.pk, 'you']), reverse('interview_transcript_txt', args=[rec.pk]),
        ]
        for url in gets:
            self.assertEqual(self.client.get(url).status_code, 404, url)
        posts = [
            reverse('interview_chunk', args=[rec.pk]), reverse('interview_finish', args=[rec.pk]),
            reverse('interview_update', args=[rec.pk]), reverse('interview_retranscribe', args=[rec.pk]),
            reverse('interview_recover', args=[rec.pk]), reverse('interview_delete', args=[rec.pk]),
        ]
        for url in posts:
            self.assertEqual(self.client.post(url).status_code, 404, url)
        self.assertNotContains(self.client.get(reverse('interview_list')), 'Acme screen')
        self.assertTrue(InterviewRecording.objects.filter(pk=rec.pk).exists())

    @override_settings(LOCAL_MODE=False)
    def test_anonymous_requests_are_sent_to_login(self):
        self.client.logout()
        for url in (reverse('interview_list'), reverse('interview_record'), reverse('interview_start')):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302)
            self.assertIn('/accounts/login/', r['Location'])

    def test_audio_is_served_with_range_support(self):
        rec = self.recording(status=InterviewRecording.STATUS_READY)
        track = InterviewTrack(recording=rec, speaker='them')
        track.audio.save('them.webm', SimpleUploadedFile('them.webm', b'0123456789'), save=False)
        track.save()
        url = reverse('interview_audio', args=[rec.pk, 'them'])

        full = self.client.get(url)
        self.assertEqual((full.status_code, full['Accept-Ranges'], full['Content-Type']), (200, 'bytes', 'audio/webm'))
        self.assertEqual(b''.join(full.streaming_content), b'0123456789')

        part = self.client.get(url, HTTP_RANGE='bytes=2-5')
        self.assertEqual((part.status_code, part['Content-Range'], part['Content-Length']), (206, 'bytes 2-5/10', '4'))
        self.assertEqual(b''.join(part.streaming_content), b'2345')
        tail = self.client.get(url, HTTP_RANGE='bytes=-3')
        self.assertEqual(b''.join(tail.streaming_content), b'789')
        open_end = self.client.get(url, HTTP_RANGE='bytes=8-')
        self.assertEqual(b''.join(open_end.streaming_content), b'89')
        self.assertEqual(self.client.get(url, HTTP_RANGE='bytes=50-60').status_code, 416)
        self.assertEqual(self.client.get(url, HTTP_RANGE='garbage').status_code, 416)
        self.assertEqual(self.client.get(reverse('interview_audio', args=[rec.pk, 'you'])).status_code, 404)

    def test_transcript_download(self):
        rec = self.recording(title='Acme: screen/1', status=InterviewRecording.STATUS_READY, transcript=[
            seg('them', 0, 3, 'Hello'), seg('you', 65, 70, 'Hi there'),
        ])
        r = self.client.get(reverse('interview_transcript_txt', args=[rec.pk]))
        self.assertIn('[0:00] Them: Hello', r.content.decode())
        self.assertIn('[1:05] You: Hi there', r.content.decode())
        self.assertIn('Acme_screen_1-transcript.txt', r['Content-Disposition'])

    def test_update_retranscribe_recover_and_delete(self):
        jd = JobDescription.objects.create(owner=self.user, title='Eng', company='Acme', content='c')
        app = Application.objects.create(owner=self.user, job_description=jd)
        rec = self.recording(status=InterviewRecording.STATUS_FAILED, error='boom')
        track = InterviewTrack(recording=rec, speaker='mixed')
        track.audio.save('mix.m4a', SimpleUploadedFile('mix.m4a', b'abc'), save=False)
        track.save()

        self.client.post(reverse('interview_update', args=[rec.pk]), {'title': 'Renamed', 'application': app.pk})
        rec.refresh_from_db()
        self.assertEqual((rec.title, rec.application), ('Renamed', app))

        self.client.post(reverse('interview_retranscribe', args=[rec.pk]))
        rec.refresh_from_db()
        self.assertEqual((rec.status, rec.error, rec.progress), ('queued', '', 0))
        self.queue_wake.assert_called()

        # A recording still in progress cannot be re-transcribed.
        self.client.post(reverse('interview_retranscribe', args=[rec.pk]))
        self.assertEqual(InterviewRecording.objects.get(pk=rec.pk).status, 'queued')

        audio_dir = Path(track.audio.path).parent
        self.assertTrue(audio_dir.exists())
        self.client.post(reverse('interview_delete', args=[rec.pk]))
        self.assertFalse(InterviewRecording.objects.filter(pk=rec.pk).exists())
        self.assertFalse(audio_dir.exists())

    def test_recover_finishes_an_interrupted_recording(self):
        rec = self.recording()
        chunks.save_chunk(rec, 'them', 0, self.blob(b'A'), 'audio/webm')
        InterviewRecording.objects.filter(pk=rec.pk).update(last_chunk_at=timezone.now() - timezone.timedelta(minutes=10))
        rec.refresh_from_db()
        self.assertTrue(rec.is_stale)
        page = self.client.get(reverse('interview_detail', args=[rec.pk]))
        self.assertContains(page, 'Finish with the audio received')

        self.client.post(reverse('interview_recover', args=[rec.pk]))
        rec.refresh_from_db()
        self.assertEqual(rec.status, 'queued')

    def test_pages_render_in_every_state(self):
        jd = JobDescription.objects.create(owner=self.user, title='Eng', company='Acme', content='c')
        app = Application.objects.create(owner=self.user, job_description=jd)
        ready = self.recording(
            application=app, status=InterviewRecording.STATUS_READY, duration_seconds=125, language='en',
            transcript=[seg('them', 0, 4, 'Why us?'), seg('you', 4, 20, 'Um, because you know the mission.')],
            stats=compute_stats([seg('them', 0, 4, 'Why us?'), seg('you', 4, 20, 'Um, because you know the mission.')], 125),
        )
        for status in ('recording', 'queued', 'transcribing', 'failed'):
            self.recording(title=status, status=status, error='boom' if status == 'failed' else '')

        for name in ('interview_list', 'interview_record', 'interview_setup', 'interview_upload'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        listing = self.client.get(reverse('interview_list'))
        for label in ('Ready', 'Failed', 'Queued', 'Transcribing', 'Recording'):
            self.assertContains(listing, label)
        for rec in InterviewRecording.objects.all():
            self.assertEqual(self.client.get(reverse('interview_detail', args=[rec.pk])).status_code, 200, rec.status)

        detail = self.client.get(reverse('interview_detail', args=[ready.pk]))
        self.assertContains(detail, 'Why us?')
        self.assertContains(detail, 'Coming soon')
        self.assertContains(detail, '2:05')
        self.assertContains(self.client.get(reverse('application_detail', args=[app.pk])), 'Acme screen')

    def test_record_page_prefills_the_application(self):
        jd = JobDescription.objects.create(owner=self.user, title='Eng', company='Acme', content='c')
        app = Application.objects.create(owner=self.user, job_description=jd)
        page = self.client.get(reverse('interview_record'), {'application': app.pk})
        self.assertContains(page, f'value="{app.pk}" selected')


class UploadViewTests(MediaTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        patcher = patch('interviews.services.queue.wake_worker')
        self.wake = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, **files):
        data = {'title': 'Phone screen', 'consent_confirmed': 'on'}
        data.update(files)
        return self.client.post(reverse('interview_upload'), data)

    def test_one_mixed_file_is_stored_and_queued(self):
        r = self.post(audio_mixed=SimpleUploadedFile('call.m4a', b'audio-bytes'))
        rec = InterviewRecording.objects.get()
        self.assertRedirects(r, reverse('interview_detail', args=[rec.pk]))
        self.assertEqual((rec.status, rec.source, rec.owner), ('queued', 'upload', self.user))
        track = rec.tracks.get()
        self.assertEqual(track.speaker, 'mixed')
        self.assertEqual(Path(track.audio.path).read_bytes(), b'audio-bytes')
        self.wake.assert_called_once()

    def test_separate_tracks(self):
        self.post(audio_them=SimpleUploadedFile('them.wav', b'T'), audio_you=SimpleUploadedFile('you.wav', b'Y'))
        self.assertEqual(sorted(InterviewRecording.objects.get().tracks.values_list('speaker', flat=True)), ['them', 'you'])

    def test_rejections(self):
        # nothing attached
        self.assertContains(self.post(), 'Choose at least one')
        # wrong extension
        self.assertContains(self.post(audio_mixed=SimpleUploadedFile('notes.exe', b'x')), 'not a supported')
        # mixed together with separate tracks
        both = self.post(audio_mixed=SimpleUploadedFile('a.mp3', b'x'), audio_you=SimpleUploadedFile('b.mp3', b'x'))
        self.assertContains(both, 'not both')
        # consent is required
        r = self.client.post(reverse('interview_upload'), {'title': 'x', 'audio_mixed': SimpleUploadedFile('a.mp3', b'x')})
        self.assertContains(r, 'allowed to record')
        self.assertEqual(InterviewRecording.objects.count(), 0)

    def test_oversized_file_is_refused(self):
        with patch('interviews.forms.MAX_UPLOAD_BYTES', 3):
            r = self.post(audio_mixed=SimpleUploadedFile('big.mp3', b'abcdef'))
        self.assertContains(r, 'larger than')
        self.assertEqual(InterviewRecording.objects.count(), 0)


# --------------------------------------------------------------------------- queue and worker

class QueueTests(MediaTestCase):
    def test_claim_next_takes_the_oldest_queued_recording_once(self):
        run = CronJobRun.objects.create(command_name='process_interview_queue', status='running')
        old = self.recording(title='old', status='queued', queued_at=timezone.now() - timezone.timedelta(hours=2))
        new = self.recording(title='new', status='queued', queued_at=timezone.now())
        self.recording(title='not queued', status='ready')

        first = queue.claim_next(run.pk)
        self.assertEqual((first.pk, first.status, first.worker_id, first.attempts), (old.pk, 'transcribing', run.pk, 1))
        self.assertEqual(queue.claim_next(run.pk).pk, new.pk)
        self.assertIsNone(queue.claim_next(run.pk))

    def test_interrupted_items_are_requeued_until_attempts_run_out(self):
        fresh = self.recording(title='fresh', status='transcribing', attempts=1)
        worn = self.recording(title='worn', status='transcribing', attempts=InterviewRecording.MAX_ATTEMPTS)
        queue.requeue_interrupted()
        fresh.refresh_from_db(); worn.refresh_from_db()
        self.assertEqual(fresh.status, 'queued')
        self.assertEqual(worn.status, 'failed')
        self.assertIn('smaller WHISPER_MODEL', worn.error)

    def test_requeue_can_be_limited_to_one_workers_items(self):
        mine = CronJobRun.objects.create(command_name='process_interview_queue', status='running')
        other = CronJobRun.objects.create(command_name='process_interview_queue', status='running')
        a = self.recording(status='transcribing', attempts=1, worker=mine)
        b = self.recording(status='transcribing', attempts=1, worker=other)
        queue.requeue_interrupted(mine.pk)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.status, b.status), ('queued', 'transcribing'))

    def test_launching_the_worker_recovers_orphans_and_spawns_one_process(self):
        from workers.services import runner as worker_runner
        orphan = self.recording(status='transcribing', attempts=1)
        with patch.object(worker_runner, '_spawn_subprocess') as spawn, self.captureOnCommitCallbacks(execute=True):
            run = worker_runner.launch_interview_queue_worker(self.user)
            again = worker_runner.launch_interview_queue_worker(self.user)
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, 'queued')
        self.assertEqual(run.command_name, 'process_interview_queue')
        self.assertIsNone(again)          # one worker at a time
        spawn.assert_called_once()

    def test_a_dead_worker_requeues_its_recording(self):
        from workers.services.lifecycle import mark_interrupted_items
        run = CronJobRun.objects.create(command_name='process_interview_queue', status='failed')
        rec = self.recording(status='transcribing', attempts=1, worker=run)
        mark_interrupted_items(run.pk)
        rec.refresh_from_db()
        self.assertEqual(rec.status, 'queued')

    def test_queue_recording_resets_state_and_wakes_the_worker(self):
        rec = self.recording(status='failed', error='boom', attempts=3, progress=40)
        with patch.object(queue, 'wake_worker') as wake:
            queue.queue_recording(rec)
        rec.refresh_from_db()
        self.assertEqual((rec.status, rec.error, rec.attempts, rec.progress), ('queued', '', 0, 0))
        wake.assert_called_once_with(self.user)


class WorkerCommandTests(MediaTestCase):
    RESULT = {
        'transcript': [seg('them', 0, 3, 'Hello?')],
        'language': 'en', 'duration': 3.0, 'stats': {'total_words': 1},
    }

    def setUp(self):
        super().setUp()
        self.run = CronJobRun.objects.create(command_name='process_interview_queue', status='running')

    def run_worker(self):
        call_command('process_interview_queue', job_run_id=self.run.pk, stdout=io.StringIO())

    def test_transcribes_everything_queued_and_publishes_results(self):
        a = self.recording(title='a', status='queued', queued_at=timezone.now())
        b = self.recording(title='b', status='queued', queued_at=timezone.now())

        def fake(recording, progress=None):
            progress(50)
            progress(100)
            return self.RESULT

        with patch('interviews.management.commands.process_interview_queue.transcribe_recording', side_effect=fake):
            self.run_worker()
        for rec in (a, b):
            rec.refresh_from_db()
            self.assertEqual((rec.status, rec.progress, rec.language, rec.duration_seconds), ('ready', 100, 'en', 3.0))
            self.assertEqual(rec.transcript, self.RESULT['transcript'])
            self.assertEqual(rec.stats, {'total_words': 1})
            self.assertIsNotNone(rec.finished_at)

    def test_a_missing_engine_fails_with_install_instructions_and_can_be_retried(self):
        rec = self.recording(status='queued', queued_at=timezone.now())
        with patch('interviews.management.commands.process_interview_queue.transcribe_recording',
                   side_effect=TranscriptionUnavailable('Install faster-whisper')):
            self.run_worker()
        rec.refresh_from_db()
        self.assertEqual((rec.status, rec.error), ('failed', 'Install faster-whisper'))

    def test_one_failure_does_not_stop_the_queue(self):
        bad = self.recording(title='bad', status='queued', queued_at=timezone.now() - timezone.timedelta(minutes=5))
        good = self.recording(title='good', status='queued', queued_at=timezone.now())
        results = [RuntimeError('decoder exploded'), self.RESULT]

        def fake(recording, progress=None):
            outcome = results.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch('interviews.management.commands.process_interview_queue.transcribe_recording', side_effect=fake):
            self.run_worker()
        bad.refresh_from_db(); good.refresh_from_db()
        self.assertEqual(bad.status, 'failed')
        self.assertIn('decoder exploded', bad.error)
        self.assertEqual(good.status, 'ready')

    def test_a_stopped_run_publishes_nothing(self):
        from workers.services.lifecycle import WorkerInterrupted
        rec = self.recording(status='queued', queued_at=timezone.now())

        def fake(recording, progress=None):
            CronJobRun.objects.filter(pk=self.run.pk).update(status='stopped')
            progress(50)

        with patch('interviews.management.commands.process_interview_queue.transcribe_recording', side_effect=fake):
            with self.assertRaises(WorkerInterrupted):
                self.run_worker()
        rec.refresh_from_db()
        self.assertNotEqual(rec.status, 'ready')

    def test_requires_a_real_run(self):
        with self.assertRaises(CommandError):
            call_command('process_interview_queue', job_run_id=999999, stdout=io.StringIO())


class EngineTests(SimpleTestCase):
    def test_missing_dependency_is_reported_not_raised_at_import(self):
        from .services import transcribe
        with patch.dict('sys.modules', {'faster_whisper': None}):
            status = transcribe.engine_status()
            self.assertFalse(status['available'])
            self.assertIn('requirements-transcription.txt', status['detail'])
            with self.assertRaises(TranscriptionUnavailable):
                transcribe.transcribe_file('/nonexistent.wav')


class CaptureMethodPagesTests(TestCase):
    """Both ways of capturing the meeting's audio are offered and explained."""

    def setUp(self):
        self.user = User.objects.create_user('capture', password='x')
        self.client.force_login(self.user)

    def test_the_record_page_offers_both_methods_with_their_instructions(self):
        page = self.client.get(reverse('interview_record'))
        for needle in ('id="mode-tab"', 'id="mode-loop"', 'id="howto-tab"', 'id="howto-loop"',
                       'Also share tab audio', 'BlackHole', 'VB-CABLE', 'PipeWire',
                       'interviews/howto.js', 'interviews/howto.css'):
            self.assertContains(page, needle)

    def test_the_setup_guide_compares_and_explains_both_methods(self):
        page = self.client.get(reverse('interview_setup'))
        for needle in ('Which method should I use?', 'data-tab-panel="tab"', 'data-tab-panel="loopback"',
                       'data-tab-panel="mac"', 'data-tab-panel="win"', 'data-tab-panel="linux"',
                       'Also share system audio'):
            self.assertContains(page, needle)


# --------------------------------------------------------------------------- capacity

class CapacityTests(SimpleTestCase):
    @override_settings(WHISPER_WORKERS='3')
    def test_worker_limit_reads_the_setting(self):
        from .services.capacity import worker_limit
        self.assertEqual(worker_limit(), 3)

    def test_worker_limit_is_clamped_and_forgives_bad_values(self):
        from .services.capacity import worker_limit
        for raw, expected in (('0', 1), ('-4', 1), ('99', 8), ('lots', 1), ('', 1), (None, 1)):
            with override_settings(WHISPER_WORKERS=raw):
                self.assertEqual(worker_limit(), expected, raw)

    @override_settings(WHISPER_CPU_THREADS='6')
    def test_an_explicit_thread_count_wins(self):
        from .services.capacity import cpu_threads
        self.assertEqual(cpu_threads(workers=4), 6)

    @override_settings(WHISPER_CPU_THREADS='0')
    def test_automatic_threads_share_the_cores_between_workers(self):
        from .services.capacity import cpu_threads
        with patch('interviews.services.capacity.os.cpu_count', return_value=16):
            self.assertEqual(cpu_threads(workers=1), 8)      # capped
            self.assertEqual(cpu_threads(workers=4), 4)
            self.assertEqual(cpu_threads(workers=16), 1)
            self.assertEqual(cpu_threads(workers=99), 1)     # never below one
        with patch('interviews.services.capacity.os.cpu_count', return_value=None):
            self.assertEqual(cpu_threads(workers=1), 2)


class ConcurrentWorkerLaunchTests(MediaTestCase):
    def launch(self):
        from workers.services import runner as worker_runner
        with patch.object(worker_runner, '_spawn_subprocess') as spawn, self.captureOnCommitCallbacks(execute=True):
            run = worker_runner.launch_interview_queue_worker(self.user)
        return run, spawn

    def running(self):
        return CronJobRun.objects.filter(command_name='process_interview_queue', status='running').count()

    @override_settings(WHISPER_WORKERS='1')
    def test_one_worker_is_the_default_even_with_work_waiting(self):
        self.recording(status='queued')
        first, _ = self.launch()
        second, spawn = self.launch()
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        spawn.assert_not_called()

    @override_settings(WHISPER_WORKERS='2')
    def test_a_second_worker_starts_only_while_work_is_waiting_and_capacity_remains(self):
        self.recording(status='queued')
        first, _ = self.launch()
        second, _ = self.launch()           # something is still waiting for a free worker
        third, _ = self.launch()            # but the limit is two
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertIsNone(third)
        self.assertEqual(self.running(), 2)

    @override_settings(WHISPER_WORKERS='2')
    def test_no_extra_worker_is_started_when_nothing_is_waiting(self):
        CronJobRun.objects.create(command_name='process_interview_queue', status='running')
        run, spawn = self.launch()
        self.assertIsNone(run)
        spawn.assert_not_called()

    @override_settings(WHISPER_WORKERS='2')
    def test_a_live_workers_recording_is_not_requeued_by_a_second_launch(self):
        live = CronJobRun.objects.create(command_name='process_interview_queue', status='running')
        busy = self.recording(status='transcribing', attempts=1, worker=live)
        self.recording(status='queued')
        run, _ = self.launch()
        busy.refresh_from_db()
        self.assertIsNotNone(run)
        self.assertEqual(busy.status, 'transcribing')

    @override_settings(WHISPER_WORKERS='2')
    def test_two_workers_never_claim_the_same_recording(self):
        a = CronJobRun.objects.create(command_name='process_interview_queue', status='running')
        b = CronJobRun.objects.create(command_name='process_interview_queue', status='running')
        self.recording(title='one', status='queued')
        self.recording(title='two', status='queued')
        got = [queue.claim_next(a.pk), queue.claim_next(b.pk), queue.claim_next(a.pk)]
        self.assertEqual({got[0].pk, got[1].pk}, set(InterviewRecording.objects.values_list('pk', flat=True)))
        self.assertIsNone(got[2])


# --------------------------------------------------------------------------- benchmark command

class BenchmarkCommandTests(MediaTestCase):
    CMD = 'interviews.management.commands.benchmark_transcription'

    def clip(self):
        path = Path(self.media) / 'clip.webm'
        path.write_bytes(b'x')
        return str(path)

    def result(self, audio=600.0, took=100.0, threads=4, peak=900):
        return {'load_seconds': 2.0, 'transcribe_seconds': took, 'audio_seconds': audio, 'threads': threads, 'peak_mb': peak}

    def run_command(self, *args, **kwargs):
        out = io.StringIO()
        call_command('benchmark_transcription', *args, stdout=out, **kwargs)
        return out.getvalue()

    def test_it_needs_audio_to_time(self):
        with self.assertRaisesMessage(CommandError, 'Give it audio'):
            self.run_command()
        with self.assertRaisesMessage(CommandError, 'File not found'):
            self.run_command('--file', '/nope/missing.wav')
        with self.assertRaisesMessage(CommandError, 'No recording with id'):
            self.run_command('--recording', '999999')
        with self.assertRaisesMessage(CommandError, '--parallel must be'):
            self.run_command('--file', self.clip(), '--parallel', '9')

    def test_a_single_run_reports_speed_and_an_hour_estimate(self):
        with patch(f'{self.CMD}.run_children', return_value=[self.result(audio=600, took=100)]) as run:
            text = self.run_command('--file', self.clip(), '--threads', '3')
        self.assertIn('6.0x faster than real time', text)
        self.assertIn('one hour of audio takes about 10 min', text)    # 3600 / 6
        self.assertIn('about 20 min', text)                            # two tracks
        run.assert_called_once()
        self.assertEqual(run.call_args.args[1], 1)
        self.assertEqual(run.call_args.args[2]['WHISPER_CPU_THREADS'], '3')

    def test_parallel_workers_are_recommended_only_when_throughput_really_rises(self):
        single = self.result(audio=600, took=100)                        # 6x
        two_good = [self.result(audio=600, took=110, threads=2, peak=800)] * 2   # 1200 s in 110 s ~ 10.9x
        two_bad = [self.result(audio=600, took=190, threads=2, peak=800)] * 2    # 1200 s in 190 s ~ 6.3x
        for group, verdict in ((two_good, 'is worth it here'), (two_bad, 'No real gain')):
            with patch(f'{self.CMD}.run_children', side_effect=[[single], group]) as run:
                text = self.run_command('--file', self.clip(), '--parallel', '2', '--model', 'base')
            self.assertIn(verdict, text)
            self.assertIn('1600 MB in all', text)
            self.assertEqual(run.call_args.args[1], 2)
            self.assertEqual(run.call_args.args[2]['WHISPER_MODEL'], 'base')

    def test_child_mode_times_one_run_and_prints_a_parsable_line(self):
        from .management.commands.benchmark_transcription import RESULT_PREFIX
        with patch('interviews.services.transcribe._load_model'), \
             patch(f'{self.CMD}.transcribe_file', return_value=([], 'en', 90.0)):
            text = self.run_command('--child', '--file', self.clip(), '--file', self.clip())
        line = next(ln for ln in text.splitlines() if ln.startswith(RESULT_PREFIX))
        data = json.loads(line[len(RESULT_PREFIX):])
        self.assertEqual(data['audio_seconds'], 180.0)
        self.assertGreaterEqual(data['transcribe_seconds'], 0)
        self.assertIn('threads', data)

    def test_child_mode_without_the_engine_fails_with_the_install_hint(self):
        with patch('interviews.services.transcribe._load_model', side_effect=TranscriptionUnavailable('not installed')):
            with self.assertRaisesMessage(CommandError, 'not installed'):
                self.run_command('--child', '--file', self.clip())
