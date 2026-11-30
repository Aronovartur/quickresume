import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ...models import InterviewRecording
from ...services.capacity import MAX_WORKERS, cpu_threads
from ...services.transcribe import TranscriptionUnavailable, transcribe_file

RESULT_PREFIX = 'BENCH_RESULT '
GAIN_WORTH_IT = 1.3  # parallel throughput must beat a single worker by this much to be worth the memory


def _peak_memory_mb():
    try:
        import resource
    except ImportError:  # Windows
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == 'darwin' else 1024))


def run_children(files, count, env_overrides):
    """
    Transcribe `files` in `count` separate processes at once and return one result dict
    per process. Separate processes are what the real workers are, so memory and CPU
    contention are measured rather than guessed.
    """
    env = {**os.environ, **env_overrides}
    command = [sys.executable, str(Path(settings.BASE_DIR) / 'manage.py'), 'benchmark_transcription', '--child']
    for path in files:
        command += ['--file', str(path)]
    procs = [subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(count)]
    results = []
    for proc in procs:
        out, err = proc.communicate()
        line = next((ln for ln in out.splitlines() if ln.startswith(RESULT_PREFIX)), None)
        if proc.returncode != 0 or line is None:
            raise CommandError(f'A benchmark process failed:\n{(err or out).strip()[-800:]}')
        results.append(json.loads(line[len(RESULT_PREFIX):]))
    return results


def _fmt_minutes(seconds):
    return f'{seconds / 60:.0f} min' if seconds >= 90 else f'{seconds:.0f} s'


class Command(BaseCommand):
    help = (
        'Time the transcription engine on this machine so you can size WHISPER_MODEL, '
        'WHISPER_WORKERS and WHISPER_CPU_THREADS with real numbers. Give it a few minutes of '
        'real speech (silence or music tells you nothing): --file clip.m4a, or --recording ID to '
        'reuse an interview you already captured. With --parallel N it also runs N at once to show '
        'whether extra workers actually raise throughput on this hardware.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--file', action='append', default=[], help='Audio file to transcribe (repeatable).')
        parser.add_argument('--recording', type=int, help='Use the audio tracks of this recording id.')
        parser.add_argument('--parallel', type=int, default=1, help=f'Also run this many at once (1-{MAX_WORKERS}).')
        parser.add_argument('--model', help='Override WHISPER_MODEL for this run.')
        parser.add_argument('--threads', type=int, help='Override WHISPER_CPU_THREADS for this run.')
        parser.add_argument('--child', action='store_true', help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        if options['child']:
            return self._child(options['file'])

        files = [Path(p) for p in options['file']]
        if options['recording']:
            recording = InterviewRecording.objects.filter(pk=options['recording']).first()
            if recording is None:
                raise CommandError(f'No recording with id {options["recording"]}.')
            files += [Path(t.audio.path) for t in recording.tracks.all() if t.audio]
        if not files:
            raise CommandError('Give it audio to time: --file path/to/clip.m4a (a few minutes of real speech) or --recording ID.')
        missing = [str(p) for p in files if not p.is_file()]
        if missing:
            raise CommandError(f'File not found: {", ".join(missing)}')
        parallel = options['parallel']
        if not 1 <= parallel <= MAX_WORKERS:
            raise CommandError(f'--parallel must be between 1 and {MAX_WORKERS}.')

        base = {}
        if options['model']:
            base['WHISPER_MODEL'] = options['model']

        def overrides(workers):
            threads = options['threads'] or cpu_threads(workers)
            return {**base, 'WHISPER_CPU_THREADS': str(threads)}

        write = self.stdout.write
        write(f'Model {options["model"] or settings.WHISPER_MODEL}, device {settings.WHISPER_DEVICE}, '
              f'compute {settings.WHISPER_COMPUTE_TYPE}, {os.cpu_count()} CPU cores.')
        write('\nOne worker...')
        single = run_children(files, 1, overrides(1))[0]

        speed = single['audio_seconds'] / single['transcribe_seconds'] if single['transcribe_seconds'] else 0
        write(f'  threads {single["threads"]}, model load {single["load_seconds"]:.1f}s, '
              f'{single["audio_seconds"]:.0f}s of audio in {single["transcribe_seconds"]:.1f}s '
              f'= {speed:.1f}x faster than real time, peak memory {single["peak_mb"]} MB')
        hour = 3600 / speed if speed else 0
        write(f'  => one hour of audio takes about {_fmt_minutes(hour)}. '
              f'A 1-hour interview recorded as two tracks is two hours of audio: about {_fmt_minutes(2 * hour)}.')

        if parallel > 1:
            write(f'\n{parallel} workers at once...')
            group = run_children(files, parallel, overrides(parallel))
            # Everyone transcribes the same files at once, so the group is as slow as its slowest member.
            audio = sum(r['audio_seconds'] for r in group)
            throughput = audio / max(max(r['transcribe_seconds'] for r in group), 0.001)
            gain = throughput / speed if speed else 0
            slowest = min(r['audio_seconds'] / r['transcribe_seconds'] for r in group if r['transcribe_seconds'])
            memory = sum(r['peak_mb'] or 0 for r in group)
            write(f'  threads each {group[0]["threads"]}, slowest worker {slowest:.1f}x real time, '
                  f'together {throughput:.1f}x real time ({gain:.2f}x one worker), memory about {memory} MB in all')
            if gain >= GAIN_WORTH_IT:
                write(self.style.SUCCESS(
                    f'  => WHISPER_WORKERS={parallel} is worth it here: {gain:.1f}x the throughput of one worker.'))
            else:
                write(self.style.WARNING(
                    f'  => No real gain from {parallel} workers on this hardware ({gain:.2f}x). '
                    'Keep WHISPER_WORKERS=1 and use the cores for one faster job.'))

    def _child(self, files):
        """One measured transcription run; prints a single machine-readable line."""
        from ...services import transcribe

        try:
            started = time.monotonic()
            transcribe._load_model()
            load = time.monotonic() - started
        except TranscriptionUnavailable as exc:
            raise CommandError(str(exc)) from exc

        audio = 0.0
        started = time.monotonic()
        for path in files:
            _segments, _language, duration = transcribe_file(path)
            audio += duration
        elapsed = time.monotonic() - started
        self.stdout.write(RESULT_PREFIX + json.dumps({
            'load_seconds': load, 'transcribe_seconds': elapsed, 'audio_seconds': audio,
            'threads': cpu_threads(), 'peak_mb': _peak_memory_mb(),
        }))
