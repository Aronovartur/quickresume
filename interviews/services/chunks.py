"""
Audio storage for interview recordings.

The browser recorder streams each track as small MediaRecorder chunks (a few
seconds each) so a crashed or closed tab loses seconds, not the interview, and so
no request approaches the proxy's body limit. Chunks land as numbered files under
MEDIA_ROOT/interviews/chunks/<token>/<track>/ and are stitched into one file per
track by finalize(). Uploaded files skip chunking and are attached whole.

Nothing here trusts the client for paths: folders come from the recording's random
token, files are named by a validated integer, and extensions come from a fixed
table, never from a client-supplied filename.
"""
import mimetypes
import os
import shutil
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from ..models import InterviewRecording, InterviewTrack

MAX_CHUNK_BYTES = 16 * 1024 * 1024
MAX_CHUNK_SEQ = 20000                      # at 5 s per chunk, ~27 hours
MAX_TRACK_BYTES = 2 * 1024 ** 3
MAX_UPLOAD_BYTES = 1024 ** 3               # per uploaded file

RECORDER_SPEAKERS = (InterviewTrack.SPEAKER_YOU, InterviewTrack.SPEAKER_THEM)

# MediaRecorder container -> file extension (any ";codecs=..." suffix is stripped first).
MIME_EXTENSIONS = {
    'audio/webm': '.webm',
    'video/webm': '.webm',
    'audio/ogg': '.ogg',
    'audio/mp4': '.m4a',
    'video/mp4': '.mp4',
}
UPLOAD_EXTENSIONS = {
    '.webm', '.ogg', '.oga', '.opus', '.mp3', '.m4a', '.mp4', '.aac', '.wav', '.flac', '.mov', '.mkv',
}


class ChunkError(ValueError):
    """The upload is invalid; the message is safe to show to the user."""


class MissingChunks(Exception):
    """finalize() was told how many chunks to expect and some never arrived."""

    def __init__(self, missing):
        self.missing = missing  # {speaker: [seq, ...]}
        super().__init__(f'Missing chunks: {missing}')


def media_root():
    return Path(settings.MEDIA_ROOT)


def chunk_dir(recording, speaker):
    return recording_chunk_root(recording) / speaker


def recording_chunk_root(recording):
    return media_root() / 'interviews' / 'chunks' / recording.token.hex


def final_dir(recording):
    return media_root() / 'interviews' / recording.token.hex


def clean_mime(value):
    base = (value or '').split(';', 1)[0].strip().lower()
    if base not in MIME_EXTENSIONS:
        raise ChunkError('Unsupported audio format from the browser recorder.')
    return base


def _part_seqs(directory):
    if not directory.is_dir():
        return []
    return sorted(int(p.stem) for p in directory.iterdir() if p.suffix == '.part' and p.stem.isdigit())


def save_chunk(recording, speaker, seq, uploaded, mime):
    """Store chunk `seq` of `speaker`'s track. Re-sending a chunk replaces it, so retries are safe."""
    if recording.status != InterviewRecording.STATUS_RECORDING:
        raise ChunkError('This recording is no longer accepting audio.')
    if speaker not in RECORDER_SPEAKERS:
        raise ChunkError('Unknown track.')
    if not (0 <= seq <= MAX_CHUNK_SEQ):
        raise ChunkError('Chunk number out of range.')
    if uploaded.size > MAX_CHUNK_BYTES:
        raise ChunkError('Chunk too large.')
    mime = clean_mime(mime)

    track, _ = InterviewTrack.objects.get_or_create(recording=recording, speaker=speaker)
    directory = chunk_dir(recording, speaker)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f'{seq:06d}.part'
    previous = target.stat().st_size if target.exists() else 0
    if track.bytes - previous + uploaded.size > MAX_TRACK_BYTES:
        raise ChunkError('This track has reached the maximum recording size.')

    partial = directory / f'{seq:06d}.tmp'
    with open(partial, 'wb') as out:
        for block in uploaded.chunks():
            out.write(block)
    os.replace(partial, target)

    InterviewTrack.objects.filter(pk=track.pk).update(
        bytes=F('bytes') + uploaded.size - previous,
        mime_type=mime if not track.mime_type else track.mime_type,
    )
    InterviewRecording.objects.filter(pk=recording.pk).update(last_chunk_at=timezone.now())
    return {'seq': seq, 'bytes': uploaded.size}


def received(recording):
    """{speaker: [seq, ...]} of the chunks stored so far."""
    return {s: _part_seqs(chunk_dir(recording, s)) for s in RECORDER_SPEAKERS}


def _assemble(recording, track, seqs):
    ext = MIME_EXTENSIONS.get(track.mime_type, '.webm')
    destination = final_dir(recording)
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / f'{track.speaker}{ext}'
    with open(target, 'wb') as out:
        for seq in seqs:
            with open(chunk_dir(recording, track.speaker) / f'{seq:06d}.part', 'rb') as part:
                shutil.copyfileobj(part, out)
    return target, target.stat().st_size


@transaction.atomic
def finalize(recording, *, expected=None, duration=None, force=False):
    """
    Stitch each track's chunks into one file and queue the recording for transcription.

    `expected` ({speaker: count}) is what the browser says it sent; if any of those
    chunks are absent this raises MissingChunks so the client can resend them. With
    `force` (the "finish with what was received" recovery path) gaps are tolerated
    and whatever arrived is used. Calling it again on a recording that has already
    been finalized is a no-op.
    """
    recording = InterviewRecording.objects.select_for_update().get(pk=recording.pk)
    if recording.status != InterviewRecording.STATUS_RECORDING:
        return recording

    have = received(recording)
    if expected and not force:
        missing = {
            speaker: [s for s in range(int(count)) if s not in set(have.get(speaker, []))]
            for speaker, count in expected.items() if speaker in RECORDER_SPEAKERS
        }
        missing = {speaker: seqs for speaker, seqs in missing.items() if seqs}
        if missing:
            raise MissingChunks(missing)

    kept = 0
    for track in list(recording.tracks.all()):
        seqs = have.get(track.speaker) or []
        if not seqs:
            track.delete()
            continue
        path, size = _assemble(recording, track, seqs)
        track.audio.name = str(path.relative_to(media_root()))
        track.chunk_count = len(seqs)
        track.bytes = size
        track.save(update_fields=['audio', 'chunk_count', 'bytes'])
        kept += 1

    for speaker in RECORDER_SPEAKERS:
        shutil.rmtree(chunk_dir(recording, speaker), ignore_errors=True)
    shutil.rmtree(recording_chunk_root(recording), ignore_errors=True)

    if duration is not None:
        recording.duration_seconds = max(0.0, float(duration))
    if kept:
        recording.status = InterviewRecording.STATUS_QUEUED
        recording.queued_at = timezone.now()
        recording.error = ''
    else:
        recording.status = InterviewRecording.STATUS_FAILED
        recording.error = 'No audio was received, so there is nothing to transcribe.'
    recording.save()
    return recording


def attach_upload(recording, speaker, uploaded):
    """Attach a whole uploaded file as `speaker`'s track."""
    ext = os.path.splitext(uploaded.name)[1].lower()
    if ext not in UPLOAD_EXTENSIONS:
        raise ChunkError(f'"{uploaded.name}" is not a supported audio or video file.')
    if uploaded.size > MAX_UPLOAD_BYTES:
        raise ChunkError(f'"{uploaded.name}" is larger than {MAX_UPLOAD_BYTES // 1024 ** 2} MB.')
    track = InterviewTrack(
        recording=recording, speaker=speaker, bytes=uploaded.size,
        mime_type=mimetypes.guess_type(uploaded.name)[0] or '',
    )
    track.audio.save(uploaded.name, uploaded, save=False)
    track.save()
    return track


def delete_files(recording):
    """Remove every file belonging to a recording (the database rows are the caller's job)."""
    shutil.rmtree(final_dir(recording), ignore_errors=True)
    shutil.rmtree(recording_chunk_root(recording), ignore_errors=True)
