"""
Cheap fit of government postings against one of the user's master resumes.

The same two signals the Jobs list uses (surveillance/services/job_ranking.py and
semantic_ranking.py), applied to GovJobPosting:

    coverage    the share of the posting's weighted vocabulary (skills, tools, phrases
                from its requirements) that the resume also contains, from the ATS
                checker's match_job_description. Free, deterministic, a few ms each.
    similarity  cosine similarity between embeddings of the resume and the posting from
                the user's own Ollama server. Optional: free, but needs Ollama running.

Neither is a verdict on fit, and they are deliberately not blended into one number: the
weights would be a guess, and where the two disagree is itself informative (see
resume/services/hybrid_fit.py). Coverage is the "Fit" column and the default ranking;
similarity is a sort order ("Closest in meaning") once postings have been embedded.

No vector database: a few hundred postings compare in Python in milliseconds, so
embeddings are stored as JSON lists (PostingEmbedding), as surveillance.JobEmbedding does.

A posting that only links to an employer's site has nothing to score until its text has
been fetched (see backfill.py); its stored description is a hand-off note, which would
score as noise, so it is left unscored instead.
"""
import hashlib

from surveillance.services.job_ranking import pick_master_resume  # noqa: F401  (re-exported for views)
from surveillance.services.semantic_ranking import BATCH_SIZE, LOOKUP_CHUNK, embed_texts, get_model

from ..models import PostingEmbedding, PostingMatch

SCORE_BUDGET = 300


def _digest(text):
    return hashlib.md5((text or '').encode('utf-8', 'ignore')).hexdigest()


def posting_text(posting):
    """The text worth scoring: title plus the posting body, or '' when the body is not here yet."""
    if posting.external_url and not posting.external_description:
        return ''
    body = posting.external_description or posting.description
    return f'{posting.title}\n{body}' if body else ''


def score_postings(postings, master, budget=SCORE_BUDGET):
    """
    Attach `.match` (a PostingMatch, or None when unscored or there is no text) to every
    posting, scoring up to `budget` uncached ones. Returns how many scoreable postings were
    left unscored because the budget ran out.
    """
    from resume.services.ats.jd.match import match_job_description

    postings = list(postings)
    cached = {m.posting_id: m for m in PostingMatch.objects.filter(master_resume=master, posting__in=postings)}

    left = 0
    for posting in postings:
        text = posting_text(posting)
        if not text:
            posting.match = None
            continue
        digest = _digest(text)
        match = cached.get(posting.pk)
        if match and match.content_hash == digest and match.master_updated_at == master.updated_at:
            posting.match = match
            continue
        if budget <= 0:
            posting.match = None
            left += 1
            continue
        budget -= 1
        report = match_job_description(text, master.content)
        posting.match, _ = PostingMatch.objects.update_or_create(
            posting=posting, master_resume=master,
            defaults={
                'coverage': report.weighted_coverage,
                'matched_count': report.matched_count,
                'total_terms': report.total_terms,
                'content_hash': digest,
                'master_updated_at': master.updated_at,
            },
        )
    return left


def rank_by_fit(postings, master):
    """(postings sorted best fit first, number left unscored). Unscored and term-less ones sink."""
    postings = list(postings)
    left = score_postings(postings, master)
    postings.sort(key=lambda p: (p.match is None or p.match.total_terms == 0, -(p.match.coverage if p.match else 0)))
    return postings, left


def _stale_postings(postings, model):
    """Scoreable postings with no embedding from `model` for their current text."""
    postings = list(postings)
    stored = {}
    for start in range(0, len(postings), LOOKUP_CHUNK):
        stored.update({e.posting_id: e for e in
                       PostingEmbedding.objects.filter(posting__in=postings[start:start + LOOKUP_CHUNK])})
    stale = []
    for posting in postings:
        text = posting_text(posting)
        if not text:
            continue
        current = stored.get(posting.pk)
        if current is None or current.model != model or current.content_hash != _digest(text):
            stale.append(posting)
    return stale


def embed_postings(user, postings, limit=None, on_progress=None):
    """Embed every posting without a current embedding (up to `limit`); returns how many.

    Raises EmbeddingError on the first failed batch; batches already stored are kept.
    """
    model = get_model(user)
    stale = _stale_postings(postings, model)
    if limit is not None:
        stale = stale[:limit]

    done = 0
    for start in range(0, len(stale), BATCH_SIZE):
        batch = stale[start:start + BATCH_SIZE]
        texts = [posting_text(p) for p in batch]
        for posting, text, vector in zip(batch, texts, embed_texts(user, texts)):
            PostingEmbedding.objects.update_or_create(
                posting=posting, defaults={'model': model, 'content_hash': _digest(text), 'vector': vector},
            )
        done += len(batch)
        if on_progress:
            on_progress(done, len(stale))
    return done


def rank_by_similarity(user, master, postings):
    """
    (postings sorted most similar to the resume first, number without a current embedding).

    Each posting gets `.similarity` (cosine, -1..1) or None when it has no embedding yet;
    those sink to the end rather than being embedded on the spot. Raises EmbeddingError
    when Ollama is not configured or unreachable (one short call, to embed the resume).
    """
    postings = list(postings)
    model = get_model(user)
    resume_vector = embed_texts(user, [master.content or ''])[0]
    stored = {e.posting_id: e for e in PostingEmbedding.objects.filter(posting__in=postings, model=model)}

    missing = 0
    for posting in postings:
        embedding, text = stored.get(posting.pk), posting_text(posting)
        if (not text or embedding is None or len(embedding.vector) != len(resume_vector)
                or embedding.content_hash != _digest(text)):
            posting.similarity = None
            missing += 1
            continue
        posting.similarity = sum(a * b for a, b in zip(resume_vector, embedding.vector))

    postings.sort(key=lambda p: (p.similarity is None, -(p.similarity or 0)))
    return postings, missing
