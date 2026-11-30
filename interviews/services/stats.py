"""
Deterministic numbers computed from a transcript — no model involved, so they are
free, instant and the same every time. The labelled "you"/"them" tracks of a browser
recording give real talk-time figures; a single mixed upload only gets the counts
that don't need to know who spoke.
"""
import re

# Single-token fillers are matched as whole words; phrases as written. "like" and
# "actually" are legitimate words, so they are counted as a rough signal, not a verdict.
FILLER_PATTERNS = {
    'um': r'\bum+\b', 'uh': r'\buh+\b', 'er': r'\ber\b', 'like': r'\blike\b',
    'you know': r'\byou know\b', 'i mean': r'\bi mean\b', 'basically': r'\bbasically\b',
    'actually': r'\bactually\b', 'sort of': r'\bsort of\b', 'kind of': r'\bkind of\b',
}
_WORD = re.compile(r"[A-Za-z0-9']+")
MAX_QUESTIONS = 30


def _words(text):
    return len(_WORD.findall(text))


def compute_stats(transcript, duration=None):
    by_speaker = {}
    for seg in transcript:
        who = by_speaker.setdefault(seg['speaker'], {'seconds': 0.0, 'words': 0, 'longest': 0.0})
        length = max(0.0, seg['end'] - seg['start'])
        who['seconds'] += length
        who['words'] += _words(seg['text'])
        who['longest'] = max(who['longest'], length)

    stats = {
        'speakers': {
            who: {'seconds': round(v['seconds'], 1), 'words': v['words'], 'longest_turn_seconds': round(v['longest'], 1)}
            for who, v in by_speaker.items()
        },
        'total_words': sum(v['words'] for v in by_speaker.values()),
    }

    you, them = by_speaker.get('you'), by_speaker.get('them')
    if you and them and (you['seconds'] + them['seconds']) > 0:
        stats['you_talk_share'] = round(you['seconds'] / (you['seconds'] + them['seconds']), 3)
    if you and you['seconds'] > 0:
        stats['you_words_per_minute'] = round(you['words'] / (you['seconds'] / 60))

    # Fillers in what *you* said when the speakers are known; otherwise in everything.
    own = ' '.join(seg['text'] for seg in transcript if seg['speaker'] == 'you') if you else \
        ' '.join(seg['text'] for seg in transcript)
    lowered = own.lower()
    fillers = {name: len(re.findall(pattern, lowered)) for name, pattern in FILLER_PATTERNS.items()}
    stats['fillers'] = {name: n for name, n in fillers.items() if n}
    stats['filler_total'] = sum(fillers.values())
    stats['fillers_are_yours'] = bool(you)

    asked_by = 'them' if them else ('speaker' if 'speaker' in by_speaker else None)
    stats['questions'] = [
        {'start': seg['start'], 'text': seg['text']}
        for seg in transcript if asked_by and seg['speaker'] == asked_by and '?' in seg['text']
    ][:MAX_QUESTIONS]

    if duration:
        stats['duration_seconds'] = round(float(duration), 1)
    return stats
