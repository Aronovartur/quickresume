"""
Append-only per-job transcript files that let the browser watch a resume
being written token by token.

Generation runs in a detached subprocess (see
surveillance/services/job_runner.py:launch_batch_resume_generation), so the
tokens are produced in a process that has no connection to the browser's
request — the web layer can only see what the worker leaves behind. The
worker appends JSONL records to a file here and the polling status endpoint
tails that file from a byte offset.

A file rather than a column on BatchResumeGenerationRequest because the
write pattern is wrong for a row: a resume is a few thousand fragments, so
storing them there means thousands of UPDATEs against the one row every
open progress page is simultaneously polling, for the whole length of a
generation. Appending to a file and tailing it by offset costs one write
per fragment and no contention at all.

Record shapes (one JSON object per line):
    {"t": "item",   "v": "Backend Engineer @ Acme"}   new resume started
    {"t": "status", "v": "Extracting keywords…"}      pipeline step, no tokens
    {"t": "delta",  "v": "…text…"}                    model output fragment
    {"t": "reasoning", "v": "…text…"}                 thinking channel, if any
    {"t": "error",  "v": "…message…"}                 item failed
    {"t": "end",    "v": "Saved as resume #12"}       item finished
"""
import json
import os
import time

from django.conf import settings

# Per-poll ceiling on how much transcript the status endpoint hands back, so
# a client that reconnects at offset 0 against a long batch can't pull the
# whole file into one JSON response.
MAX_CHUNK_BYTES = 256 * 1024

# Transcripts are a live-view convenience, not a record — the resume itself
# is in the database. Anything older than this is deleted on the next run.
STREAM_MAX_AGE_SECONDS = 3 * 24 * 60 * 60


def stream_dir():
    return os.path.join(settings.MEDIA_ROOT, 'streams')


def stream_path(job_run_id):
    return os.path.join(stream_dir(), f'job_{job_run_id}.jsonl')


def prune_streams(max_age_seconds=STREAM_MAX_AGE_SECONDS):
    """Delete transcripts older than max_age_seconds. Best-effort."""
    cutoff = time.time() - max_age_seconds
    try:
        entries = os.listdir(stream_dir())
    except OSError:
        return
    for name in entries:
        path = os.path.join(stream_dir(), name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


class StreamWriter:
    """
    Writes one job's transcript. A no-op when job_run_id is None, so running
    batch_generate_resumes by hand (or under test) behaves exactly as it did
    before streaming existed.

    Every record is flushed immediately: the point is that a *different*
    process can read it a few milliseconds later.
    """

    def __init__(self, job_run_id):
        self.job_run_id = job_run_id
        self._fh = None
        if job_run_id is None:
            return
        try:
            os.makedirs(stream_dir(), exist_ok=True)
            prune_streams()
            self._fh = open(stream_path(job_run_id), 'a', encoding='utf-8')
        except OSError:
            self._fh = None  # streaming is decoration; never fail a run over it

    def _emit(self, kind, value):
        if self._fh is None:
            return
        try:
            self._fh.write(json.dumps({'t': kind, 'v': value}, ensure_ascii=False) + '\n')
            self._fh.flush()
        except (OSError, ValueError):
            self._fh = None

    def item(self, label):
        self._emit('item', label)

    def status(self, message):
        self._emit('status', message)

    def delta(self, text):
        if text:
            self._emit('delta', text)

    def reasoning(self, text):
        if text:
            self._emit('reasoning', text)

    def error(self, message):
        self._emit('error', message)

    def end(self, message=''):
        self._emit('end', message)

    def close(self):
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


def read_stream(job_run_id, offset=0):
    """
    Return (text, new_offset) for everything appended past `offset`.

    Only whole lines are returned — the tail is cut back to the last newline
    — which keeps a reader from ever seeing half a JSON record or half a
    multi-byte character, since the writer only ever emits complete lines.
    """
    if job_run_id is None:
        return '', offset
    try:
        with open(stream_path(job_run_id), 'rb') as fh:
            fh.seek(offset)
            chunk = fh.read(MAX_CHUNK_BYTES)
    except OSError:
        return '', offset

    cut = chunk.rfind(b'\n')
    if cut == -1:
        return '', offset
    complete = chunk[:cut + 1]
    return complete.decode('utf-8', errors='replace'), offset + len(complete)
