"""
Filters for the sourced-jobs list (surveillance/jobs).

Job.location is free text straight from the ATS ("Toronto", "Vancouver, BC",
"Remote - Canada", "Barcelona; Remote - IL, USA"), so there is no country
column to filter on. "Canada" is therefore a keyword expansion rather than an
exact match: the word itself, province names, major Canadian cities, and the
two-letter province codes written the way locations write them (", ON").

Deliberately left out because the same text means somewhere else too:
Victoria, London and Hamilton (Australia/UK/NZ), and the codes NT, NL, PE,
NU and YT (Australia's Northern Territory, the Netherlands). A bare "Remote"
carries no country at all, so it only shows up under `include_unknown`.
"""
import datetime

from django.contrib.postgres.search import SearchQuery
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

DEFAULT_LOCATION = 'canada'
MAX_AGE_CHOICES = [('', 'Any age'), ('7', 'Last 7 days'), ('14', 'Last 14 days'), ('30', 'Last 30 days'), ('60', 'Last 60 days')]
# A job older than this is flagged "stale" in the list.
STALE_AFTER_DAYS = 60

_CANADA_WORDS = (
    'canada', 'ontario', 'british columbia', 'alberta', 'quebec', 'québec', 'manitoba',
    'saskatchewan', 'nova scotia', 'new brunswick', 'newfoundland', 'prince edward island',
    'yukon', 'northwest territories', 'nunavut',
    'toronto', 'vancouver', 'montreal', 'montréal', 'calgary', 'ottawa', 'edmonton',
    'winnipeg', 'mississauga', 'brampton', 'markham', 'vaughan', 'richmond hill', 'oakville',
    'burlington, on', 'waterloo', 'kitchener', 'guelph', 'halifax', 'saskatoon', 'regina',
    'burnaby', 'surrey, bc', 'kelowna', 'gatineau', 'fredericton', 'moncton', 'quebec city',
)
# Case-sensitive on purpose: "ON" the province, not "on" the word. The code has
# to follow a comma, semicolon, bracket or space and end the string or be
# followed by one of those, so "ON-SITE" does not match.
_CANADA_CODES_REGEX = r'(^|[,;(]\s*|\s)(ON|BC|AB|QC|MB|SK|NS|NB)(\s*[,;)]|\s*$|\s)'


def canada_q():
    q = Q(location__regex=_CANADA_CODES_REGEX)
    for word in _CANADA_WORDS:
        q |= Q(location__icontains=word)
    return q


def location_q(text):
    """Q for a user-typed location. 'canada' expands; anything else is a substring match."""
    text = (text or '').strip()
    if not text:
        return Q()
    if text.lower() == DEFAULT_LOCATION:
        return canada_q()
    return Q(location__icontains=text)


def unknown_location_q():
    """Jobs whose location says nothing about a country: blank, or a bare 'Remote'."""
    return Q(location='') | Q(location__iexact='remote')


def parse_filters(params):
    """
    Normalise request.GET into the filter state. Location defaults to Canada
    only when the parameter is absent altogether — a submitted-but-empty box
    means "any location".
    """
    return {
        'q': (params.get('q') or '').strip(),
        'location': params.get('location', DEFAULT_LOCATION).strip() if 'location' in params else DEFAULT_LOCATION,
        'include_unknown': params.get('include_unknown') == '1',
        'work_mode': params.get('work_mode', ''),
        'source': params.get('source', ''),
        'company': params.get('company', ''),
        'max_age': params.get('max_age', '') if params.get('max_age', '') in {v for v, _ in MAX_AGE_CHOICES} else '',
        'show_closed': params.get('show_closed') == '1',
        'sort': params.get('sort', 'newest'),
        'resume': params.get('resume', ''),
    }


def listed_at_expression():
    """When a job counts as posted: the ATS's own date, else the day we first saw it."""
    return Coalesce('posted_at', 'first_seen_at')


def newest_first(queryset):
    return queryset.annotate(listed_at=listed_at_expression()).order_by('-listed_at', '-pk')


def apply_filters(queryset, filters):
    if filters['company']:
        queryset = queryset.filter(company_id=filters['company'])
    if not filters['show_closed']:
        queryset = queryset.filter(closed_at__isnull=True)
    if filters['max_age']:
        cutoff = timezone.now() - datetime.timedelta(days=int(filters['max_age']))
        queryset = queryset.annotate(_listed=listed_at_expression()).filter(_listed__gte=cutoff)
    if filters['work_mode']:
        queryset = queryset.filter(work_mode=filters['work_mode'])
    if filters['source']:
        queryset = queryset.filter(source=filters['source'])
    if filters['q']:
        queryset = queryset.filter(search_vector=SearchQuery(filters['q'], config='english', search_type='websearch'))
    if filters['location']:
        wanted = location_q(filters['location'])
        if filters['include_unknown']:
            wanted |= unknown_location_q()
        queryset = queryset.filter(wanted)
    return queryset
