"""
Meaning-based ranking of sourced jobs against one of the user's master resumes,
as a companion to the keyword coverage in job_ranking.py. Keyword coverage only
sees words the resume shares with a posting; embeddings also place "led a
support team" near "customer success manager". Ported from JobOSI's
Ollama + pgvector ranking, minus the Postgres extension.

Embeddings come from the user's own Ollama server (Settings -> Ollama address),
so nothing leaves their machine and there is no API charge. Jobs are embedded
ahead of time by `manage.py embed_jobs`; opening the job list only embeds the
resume (one short call) and compares it with what is already stored, so the
page never stalls on a backlog. Like keyword coverage this is a sort order, not
a verdict on fit.
"""
import hashlib
import math

import requests

from resume.models import AppSettings
from resume.services.ollama import get_base_url

from ..models import JobEmbedding
from .job_ranking import job_text

DEFAULT_MODEL = 'nomic-embed-text'
MODEL_SETTING = 'ollama_embed_model'
BATCH_SIZE = 16
LOOKUP_CHUNK = 1000  # ids per IN (...) query, well under the driver's parameter limit
# nomic-embed-text reads 2k tokens by default; ~6k characters stays inside that
# for ordinary English while still covering a whole posting.
MAX_CHARS = 6000
VECTOR_DECIMALS = 5


class EmbeddingError(RuntimeError):
    """The embedding server is not configured, unreachable, or answered unusably."""


def get_model(user):
    return (AppSettings.get(MODEL_SETTING, '', user=user) or '').strip() or DEFAULT_MODEL


def _digest(text):
    return hashlib.md5(text.encode('utf-8', 'ignore')).hexdigest()


def _unit(vector):
    norm = math.sqrt(sum(x * x for x in vector))
    if not norm:
        raise EmbeddingError('Ollama returned an all-zero embedding.')
    return [round(x / norm, VECTOR_DECIMALS) for x in vector]


def embed_texts(user, texts):
    """Unit-length embeddings for `texts`, in order, from the user's Ollama server."""
    base_url = get_base_url(user)
    if not base_url:
        raise EmbeddingError('Set your Ollama server address in Settings to rank by meaning.')
    model = get_model(user)
    try:
        response = requests.post(
            f'{base_url}/api/embed', json={'model': model, 'input': [t[:MAX_CHARS] for t in texts]},
            timeout=(10, 300), allow_redirects=False,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        raise EmbeddingError(
            f'Ollama embedding request failed. Check the server is running and the model is installed (ollama pull {model}).'
        ) from exc
    except ValueError as exc:
        raise EmbeddingError('Ollama returned an invalid response.') from exc

    vectors = data.get('embeddings') if isinstance(data, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(texts) or not all(isinstance(v, list) and v for v in vectors):
        raise EmbeddingError(data.get('error') if isinstance(data, dict) and data.get('error') else 'Ollama returned no embeddings.')
    return [_unit(v) for v in vectors]


def _stale_jobs(jobs, model):
    """The subset of `jobs` with no embedding from `model` for their current text."""
    jobs = list(jobs)
    stored = {}
    for start in range(0, len(jobs), LOOKUP_CHUNK):
        chunk = jobs[start:start + LOOKUP_CHUNK]
        stored.update({e.job_id: e for e in JobEmbedding.objects.filter(job__in=chunk)})
    stale = []
    for job in jobs:
        current = stored.get(job.pk)
        if current is None or current.model != model or current.content_hash != _digest(job_text(job)):
            stale.append(job)
    return stale


def embed_jobs(user, jobs, limit=None, on_progress=None):
    """
    Embed every job in `jobs` that has no current embedding (up to `limit`).
    Returns how many were embedded. Raises EmbeddingError on the first failed batch;
    batches already stored are kept.
    """
    model = get_model(user)
    stale = _stale_jobs(jobs, model)
    if limit is not None:
        stale = stale[:limit]

    done = 0
    for start in range(0, len(stale), BATCH_SIZE):
        batch = stale[start:start + BATCH_SIZE]
        texts = [job_text(job) for job in batch]
        for job, text, vector in zip(batch, texts, embed_texts(user, texts)):
            JobEmbedding.objects.update_or_create(
                job=job, defaults={'model': model, 'content_hash': _digest(text), 'vector': vector},
            )
        done += len(batch)
        if on_progress:
            on_progress(done, len(stale))
    return done


def rank_by_similarity(user, master, jobs):
    """
    (jobs sorted most similar to the resume first, number without a current embedding).

    Each returned job gets `.similarity` (cosine, -1..1) or None when it has not been
    embedded yet; those sink to the end rather than being embedded on the spot.
    """
    jobs = list(jobs)
    model = get_model(user)
    resume_vector = embed_texts(user, [master.content or ''])[0]

    stored = {
        e.job_id: e for e in JobEmbedding.objects.filter(job__in=jobs, model=model)
    }
    unembedded = 0
    for job in jobs:
        embedding = stored.get(job.pk)
        if (embedding is None or len(embedding.vector) != len(resume_vector)
                or embedding.content_hash != _digest(job_text(job))):
            job.similarity = None
            unembedded += 1
            continue
        job.similarity = sum(a * b for a, b in zip(resume_vector, embedding.vector))

    jobs.sort(key=lambda j: (j.similarity is None, -(j.similarity or 0)))
    return jobs, unembedded
