"""
Single source of truth for "what ATS does this careers_url run on, and what's
the board token / org slug embedded in it."

The pattern table below is a right-sized port of OpenPostings'
server/helpers/normalize-ats.js (a sibling project with 86 ATS-specific
scrapers) — general commercial ATS platforms only. Government/education-only
boards (GovernmentJobs, PoliceApp, USAJobs, K12JobSpot, CalCareers, CalOpps,
StateJobsNY, EdJoin, SchoolSpring, AcademicJobsOnline, Webcruiter) are
intentionally left out: OpenPostings scrapes those as one shared dynamic
index, not per-company, so they don't fit this project's per-company model
and aren't relevant to typical tech-company career pages anyway.

Detection is intentionally URL-pattern based, not content/HTML sniffing —
cheap, deterministic, and works even for companies we don't have a native
scraper for yet (still useful: it fixes ats_type so future adapters have a
head start, and it's what the manual edit form's "known ATS" datalist uses).
"""

import re
from urllib.parse import urlparse

# (display_name, compiled_hostname/path regex). Matched against the raw
# careers_url string, not just the hostname, since a few patterns need path
# context too (BambooHR, careerspage.io) to avoid false positives.
_ATS_URL_PATTERNS = [
    ('Greenhouse', re.compile(r'(?:job-boards|boards)\.greenhouse\.io', re.I)),
    ('Lever', re.compile(r'jobs\.lever\.co', re.I)),
    ('Ashby', re.compile(r'jobs\.ashbyhq\.com', re.I)),
    ('Workday', re.compile(r'myworkdayjobs\.com', re.I)),
    ('SmartRecruiters', re.compile(r'(?:jobs|careers)\.smartrecruiters\.com', re.I)),
    ('BambooHR', re.compile(r'(?<!www)\.bamboohr\.com', re.I)),
    ('Workable', re.compile(r'apply\.workable\.com', re.I)),
    ('iCIMS', re.compile(r'\.icims\.com', re.I)),
    ('JazzHR', re.compile(r'\.applytojob\.com', re.I)),
    ('Recruitee', re.compile(r'\.recruitee\.com', re.I)),
    ('Jobvite', re.compile(r'jobs\.jobvite\.com|careers\.jobvite\.com', re.I)),
    ('ApplicantPro', re.compile(r'\.applicantpro\.com', re.I)),
    ('TheApplicantManager', re.compile(r'theapplicantmanager\.com', re.I)),
    ('BreezyHR', re.compile(r'\.breezy\.hr', re.I)),
    ('ZohoRecruit', re.compile(r'\.zohorecruit\.com', re.I)),
    ('ApplicantAI', re.compile(r'applicantai\.com', re.I)),
    ('Gem', re.compile(r'jobs\.gem\.com', re.I)),
    ('JobAps', re.compile(r'\.jobapscloud\.com', re.I)),
    ('JOIN', re.compile(r'join\.com', re.I)),
    ('TalentReef', re.compile(r'jobappnetwork\.com', re.I)),
    ('CareerPlug', re.compile(r'\.careerplug\.com', re.I)),
    ('ADP MyJobs', re.compile(r'myjobs\.adp\.com', re.I)),
    ('Paycor', re.compile(r'recruitingbypaycor\.com', re.I)),
    ('PaycomOnline', re.compile(r'paycomonline\.net', re.I)),
    ('PrismHR', re.compile(r'\.prismhr-hire\.com', re.I)),
    ('SilkRoad', re.compile(r'jobs\.silkroad\.com', re.I)),
    ('ADP Workforce Now', re.compile(r'workforcenow\.adp\.com', re.I)),
    ('CareersPage', re.compile(r'careerspage\.io', re.I)),
    ('Oracle', re.compile(r'\.oraclecloud\.com.*hcmui/candidateexperience', re.I)),
    ('Paylocity', re.compile(r'recruiting\.paylocity\.com', re.I)),
    ('Eightfold', re.compile(r'eightfold\.ai', re.I)),
    ('PageUp', re.compile(r'careers\.pageuppeople\.com', re.I)),
    ('Hirebridge', re.compile(r'recruit\.hirebridge\.com', re.I)),
    ('BrassRing', re.compile(r'sjobs\.brassring\.com', re.I)),
    ('Applitrack', re.compile(r'\.applitrack\.com', re.I)),
    ('HiBob', re.compile(r'careers\.hibob\.com', re.I)),
    ('isolved', re.compile(r'\.isolvedhire\.com', re.I)),
    ('Avature', re.compile(r'\.avature\.net', re.I)),
    ('Comeet', re.compile(r'comeet\.com', re.I)),
    ('FactorialHR', re.compile(r'\.factorialhr\.com', re.I)),
    ('Hireology', re.compile(r'careers\.hireology\.com', re.I)),
    ('HiringPlatform', re.compile(r'\.hiringplatform\.com', re.I)),
    ('Homerun', re.compile(r'\.homerun\.co', re.I)),
    ('JibeApply', re.compile(r'\.jibeapply\.com', re.I)),
    ('Jobs2Web', re.compile(r'\.jobs2web\.com', re.I)),
    ('Occupop', re.compile(r'occupop-careers\.com', re.I)),
    ('PeopleAdmin', re.compile(r'\.peopleadmin\.com', re.I)),
    ('Personio', re.compile(r'jobs\.personio\.com', re.I)),
    ('Recruiterflow', re.compile(r'recruiterflow\.com', re.I)),
    ('Softgarden', re.compile(r'\.softgarden\.io', re.I)),
    ('Trakstar', re.compile(r'hire\.trakstar\.com|recruiterbox\.com|trakstarhire\.com', re.I)),
    ('UKG', re.compile(r'ukg\.net|rec\.pro\.ukg\.net', re.I)),
    ('UltiPro', re.compile(r'recruiting\.ultipro\.com', re.I)),
    ('Taleo', re.compile(r'\.taleo\.net', re.I)),
    ('YCombinator', re.compile(r'ycombinator\.com/companies', re.I)),
    ('Yello', re.compile(r'\.yello\.co', re.I)),
    ('Crelate', re.compile(r'jobs\.crelate\.com', re.I)),
    ('Manatal', re.compile(r'\.careers-page\.com', re.I)),
    ('CareerPuck', re.compile(r'careerpuck\.com', re.I)),
    ('Fountain', re.compile(r'web\.fountain\.com', re.I)),
    ('Getro', re.compile(r'\.getro\.com', re.I)),
    ('Oorwin', re.compile(r'\.oorwin\.(?:com|ai)', re.I)),
    ('HRMDirect', re.compile(r'\.hrmdirect\.com', re.I)),
    ('Talentlyft', re.compile(r'\.talentlyft\.com', re.I)),
    ('Talexio', re.compile(r'\.talexio\.com', re.I)),
    ('Teamtailor', re.compile(r'\.teamtailor\.com', re.I)),
    ('Freshteam', re.compile(r'\.freshteam\.com', re.I)),
    ('AgileHR', re.compile(r'\.agilehr\.com', re.I)),
    ('SageHR', re.compile(r'talent\.sage\.hr', re.I)),
    ('Loxo', re.compile(r'app\.loxo\.co', re.I)),
    ('PeopleForce', re.compile(r'\.peopleforce\.io', re.I)),
    ('Simplicant', re.compile(r'\.simplicant\.com', re.I)),
    ('PinpointHQ', re.compile(r'\.pinpointhq\.com', re.I)),
    ('RecruitCRM', re.compile(r'recruitcrm\.io', re.I)),
    ('Rippling', re.compile(r'ats\.rippling\.com', re.I)),
    ('SAP HR Cloud', re.compile(r'\.jobs\.hr\.cloud\.sap', re.I)),
    ('Dover', re.compile(r'app\.dover\.com', re.I)),
    ('Snaphunt', re.compile(r'\.snaphunt\.com', re.I)),
]

# Single source of truth for the "known" ATS names — reused by the manual
# edit form's datalist so typed values line up with what detection produces.
KNOWN_ATS_TYPES = [name for name, _pattern in _ATS_URL_PATTERNS]


def detect_ats_from_url(url):
    """Best-effort ATS name from a careers URL's domain pattern. '' if unrecognized."""
    if not url:
        return ''
    for name, pattern in _ATS_URL_PATTERNS:
        if pattern.search(url):
            return name
    return ''


def _first_path_segment(url):
    """First non-empty path segment of a URL, e.g. '/mongodb/' -> 'mongodb'. '' if none."""
    try:
        parsed = urlparse(url or '')
    except ValueError:
        return ''
    for segment in parsed.path.split('/'):
        segment = segment.strip()
        if segment:
            return segment
    return ''


def extract_greenhouse_token(url):
    """Board token from a boards.greenhouse.io or job-boards.greenhouse.io URL. '' if not found."""
    if not url or not re.search(r'(?:job-boards|boards)\.greenhouse\.io', url, re.I):
        return ''
    return _first_path_segment(url)


def extract_lever_org(url):
    """Organization slug from a jobs.lever.co URL. '' if not found."""
    if not url or not re.search(r'jobs\.lever\.co', url, re.I):
        return ''
    return _first_path_segment(url)


def extract_ashby_org(url):
    """Organization hosted-jobs-page slug from a jobs.ashbyhq.com URL. '' if not found."""
    if not url or not re.search(r'jobs\.ashbyhq\.com', url, re.I):
        return ''
    return _first_path_segment(url)


def extract_bamboohr_org(url):
    """Tenant subdomain from an {org}.bamboohr.com URL (board or posting). '' if not found."""
    if not url:
        return ''
    match = re.search(r'https?://([a-z0-9][a-z0-9-]*)\.bamboohr\.com', url, re.I)
    if not match or match.group(1).lower() == 'www':
        return ''
    return match.group(1).lower()


def extract_smartrecruiters_org(url):
    """Company identifier from a jobs.smartrecruiters.com URL (board or posting). '' if not found."""
    if not url or not re.search(r'(?:jobs|careers)\.smartrecruiters\.com', url, re.I):
        return ''
    return _first_path_segment(url)


_LOCALE_SEGMENT_RE = re.compile(r'^[a-z]{2}(?:-[a-z]{2})?$', re.I)


def extract_rippling_org(url):
    """Board slug from an ats.rippling.com URL, skipping an optional locale prefix. '' if not found."""
    if not url or not re.search(r'ats\.rippling\.com', url, re.I):
        return ''
    try:
        segments = [seg for seg in urlparse(url).path.split('/') if seg.strip()]
    except ValueError:
        return ''
    if len(segments) >= 2 and _LOCALE_SEGMENT_RE.match(segments[0]) and segments[1].lower() != 'jobs':
        segments = segments[1:]
    return segments[0].strip() if segments else ''
