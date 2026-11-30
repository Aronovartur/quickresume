"""Turn a recording's audio tracks into one speaker-labelled, time-ordered transcript."""
import re
from difflib import SequenceMatcher
from itertools import chain

from .stats import compute_stats
from .transcribe import transcribe_file

SPEAKER_LABELS = {'you': 'you', 'them': 'them', 'mixed': 'speaker'}
_NON_WORD = re.compile(r'[^a-z0-9 ]+')
BLEED_SIMILARITY = 0.75


def _normalize(text):
    return _NON_WORD.sub('', text.lower()).strip()


def _overlap(a, b):
    return max(0.0, min(a['end'], b['end']) - max(a['start'], b['start']))


def drop_bleed(yours, theirs):
    """
    Remove segments from your mic that are just the other person's voice leaking in
    through speakers. A segment counts as bleed when it overlaps a "them" segment in
    time and says nearly the same thing. Genuine crosstalk — different words at the
    same moment — is kept.
    """
    kept = []
    for mine in yours:
        length = max(mine['end'] - mine['start'], 0.01)
        is_copy = any(
            _overlap(mine, other) >= 0.5 * min(length, max(other['end'] - other['start'], 0.01))
            and SequenceMatcher(None, _normalize(mine['text']), _normalize(other['text'])).ratio() >= BLEED_SIMILARITY
            for other in theirs
        )
        if not is_copy:
            kept.append(mine)
    return kept


def transcribe_recording(recording, *, progress=None, transcriber=transcribe_file):
    """
    Transcribe every track of `recording` and merge the results. `progress(percent)`
    is called as work advances. Returns {"transcript", "language", "duration", "stats"}.
    """
    tracks = [t for t in recording.tracks.all() if t.audio]
    if not tracks:
        raise ValueError('This recording has no audio to transcribe.')

    by_speaker = {}
    duration = float(recording.duration_seconds or 0)
    language = ''
    for index, track in enumerate(tracks):
        def report(fraction, index=index):
            if progress:
                progress(int(100 * (index + fraction) / len(tracks)))

        # The first track's detected language is reused so a short, quiet second
        # track isn't mis-detected as something else.
        segments, detected, length = transcriber(track.audio.path, on_progress=report, language=language or None)
        label = SPEAKER_LABELS[track.speaker]
        by_speaker[label] = [{**seg, 'speaker': label} for seg in segments]
        language = language or detected or ''
        duration = max(duration, length or 0)

    if 'you' in by_speaker and 'them' in by_speaker:
        by_speaker['you'] = drop_bleed(by_speaker['you'], by_speaker['them'])

    transcript = sorted(chain.from_iterable(by_speaker.values()), key=lambda s: (s['start'], s['end']))
    if transcript:
        duration = max(duration, transcript[-1]['end'])
    return {
        'transcript': transcript,
        'language': language,
        'duration': duration or None,
        'stats': compute_stats(transcript, duration),
    }
