import logging

from ..models import EnrichmentLog

logger = logging.getLogger('surveillance')


def transition_status(company, new_status, reason, extra_fields=None):
    """
    Persist a Company.enrichment_status change (plus any accompanying
    field updates) in one save, and record an EnrichmentLog row + a log
    line whenever the status actually changes — so `manual_review`
    outcomes can be audited without reconstructing history from job data.
    """
    old_status = company.enrichment_status
    company.enrichment_status = new_status

    fields = set(extra_fields or [])
    fields.add('enrichment_status')
    company.save(update_fields=list(fields))

    if old_status != new_status:
        EnrichmentLog.objects.create(
            company=company, old_status=old_status, new_status=new_status, reason=reason,
        )
        logger.info(
            'Company %s (%s): %s -> %s — %s',
            company.id, company.name, old_status, new_status, reason,
        )
