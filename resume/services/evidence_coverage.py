"""Which of a posting's key terms have a saved proof sentence behind them.

Deterministic, no LLM: the posting's terms come from the same extractor as the
JD keyword coverage report, and each is looked up in the owner's current
(not-yet-corrected) evidence. A term with no match is a gap to fill with a real
"verb, scope, result" sentence, not something to let a model invent.
"""
from resume.models import CandidateEvidence
from resume.services.ats.jd.match import _lookup, _phrase_counts, extract_jd_terms

# The posting's most heavily weighted terms are the ones it "kept repeating".
TOP_TERMS = 12


def evidence_coverage(owner, job_description, *, limit=TOP_TERMS):
    terms = extract_jd_terms(job_description.content or '')[:limit]
    evidence = list(CandidateEvidence.objects.filter(owner=owner, corrections__isnull=True))
    indexed = [(item, _phrase_counts(f'{item.title}\n{item.statement}')[0]) for item in evidence]

    rows = []
    for entry in terms:
        proofs = [item for item, counts in indexed if _lookup(counts, entry['term'])]
        rows.append({**entry, 'evidence': proofs})

    covered = sum(1 for row in rows if row['evidence'])
    return {'rows': rows, 'covered': covered, 'total': len(rows), 'evidence_count': len(evidence)}
