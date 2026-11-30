"""
Django settings for quickresume project.
"""

import os
from pathlib import Path

# Load .env file if present
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: don't run with debug turned on in production!
# Defaults to False — you must opt into DEBUG explicitly for local dev.
DEBUG = os.environ.get('DEBUG', 'False').lower() in ('true', '1', 'yes')

# SECURITY WARNING: keep the secret key used in production secret!
_INSECURE_DEV_KEY = 'django-insecure-dev-key-change-this-in-production-12345678901234567890'
SECRET_KEY = os.environ.get('SECRET_KEY', '')
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = _INSECURE_DEV_KEY
    else:
        raise RuntimeError(
            'SECRET_KEY environment variable is not set. Refusing to start with '
            'DEBUG=False and no secret key — set SECRET_KEY in your .env.'
        )

# OpenRouter API Key (can also be set via AppSettings in DB)
OPENROUTER_API_KEY = os.environ.get('OPENROUTER_API_KEY', '')

# Surveillance app — Greenhouse company enrichment / job scraping pipeline
BRAVE_SEARCH_API_KEY = os.environ.get('BRAVE_SEARCH_API_KEY', '')
PERPLEXITY_API_KEY = os.environ.get('PERPLEXITY_API_KEY', '')

# Gmail connector — OAuth2 client for the "Sync Gmail" application-status
# feature (resume/services/gmail.py). Create these at
# https://console.cloud.google.com/apis/credentials (OAuth client ID ->
# Web application), with an authorized redirect URI of
# "https://<your-domain>/settings/gmail/callback/". Keep the OAuth consent
# screen in Testing mode with just your own account added as a test user —
# no Google verification review is needed for personal use.
GOOGLE_OAUTH_CLIENT_ID = os.environ.get('GOOGLE_OAUTH_CLIENT_ID', '')
GOOGLE_OAUTH_CLIENT_SECRET = os.environ.get('GOOGLE_OAUTH_CLIENT_SECRET', '')


# Hosts this Django instance will answer for. Comma-separated env var, e.g.
# "resume.example.com,www.resume.example.com". Defaults to localhost for dev.
_allowed_hosts_env = os.environ.get('ALLOWED_HOSTS', '')
if _allowed_hosts_env:
    ALLOWED_HOSTS = [h.strip() for h in _allowed_hosts_env.split(',') if h.strip()]
elif DEBUG:
    ALLOWED_HOSTS = ['localhost', '127.0.0.1']
else:
    raise RuntimeError(
        'ALLOWED_HOSTS environment variable is not set. Refusing to start with '
        'DEBUG=False and no allowed hosts.'
    )

# Origins allowed to submit cross-site POSTs that carry Django's CSRF cookie
# (the browser session — not the JD-push API, which uses a per-user
# JDPushToken instead). Comma-separated env var, e.g. "https://resume.example.com".
_csrf_trusted_env = os.environ.get('CSRF_TRUSTED_ORIGINS', '')
CSRF_TRUSTED_ORIGINS = [o.strip() for o in _csrf_trusted_env.split(',') if o.strip()]

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.postgres',
    'resume',
    'workers',
    'surveillance',
    'advisor',
    'model_gym',
    'govjobs',
    'remotejobs',
    'analysis',
    'interviews',
    'factbase',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'resume.middleware.ContentSecurityPolicyMiddleware',
    'resume.middleware.RequireLoginMiddleware',
]

ROOT_URLCONF = 'quickresume.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'quickresume.wsgi.application'

# Database — PostgreSQL. Switched from SQLite because SQLite's single-writer
# lock started producing real "database is locked" errors once more than one
# process could write at the same time (multiple users, plus the Cron Jobs
# page launching subprocesses that write while the web server is also
# reading/writing). Defaults below match the local dev role/database created
# during setup — override via env vars for anywhere else (prod sets all of
# these explicitly).
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ.get('PGDATABASE', 'quickresume'),
        'USER': os.environ.get('PGUSER', 'quickresume'),
        'PASSWORD': os.environ.get('PGPASSWORD', ''),
        'HOST': os.environ.get('PGHOST', 'localhost'),
        'PORT': os.environ.get('PGPORT', '5432'),
    }
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Internationalization
LANGUAGE_CODE = 'en-us'
# Display timezone — data is still stored in UTC (USE_TZ=True) regardless.
# Override with the TIME_ZONE env var for a different deployment.
TIME_ZONE = os.environ.get('TIME_ZONE', 'America/New_York')
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files — generated PDFs and cover letters are stored here on disk.
# Override MEDIA_ROOT env var to point to a different folder (e.g. external drive).
MEDIA_ROOT = Path(os.environ.get('MEDIA_ROOT', str(BASE_DIR / 'media')))
MEDIA_URL = '/media/'

# Interview transcription (interviews app) — faster-whisper, run locally. The model
# downloads on first use into WHISPER_MODEL_DIR, which lives under MEDIA_ROOT so it
# survives container rebuilds. "base" is fast and rough; "small" is a good default for
# clear speech; "medium"/"large-v3" are more accurate and much slower on a CPU.
WHISPER_MODEL = os.environ.get('WHISPER_MODEL', 'small')
WHISPER_DEVICE = os.environ.get('WHISPER_DEVICE', 'auto')
WHISPER_COMPUTE_TYPE = os.environ.get('WHISPER_COMPUTE_TYPE', 'int8')
WHISPER_MODEL_DIR = Path(os.environ.get('WHISPER_MODEL_DIR', str(MEDIA_ROOT / 'whisper-models')))
# How many recordings are transcribed at the same time (1-8). Each one is its own
# process with its own copy of the model in memory. WHISPER_CPU_THREADS is the threads
# each uses; 0 = automatic (the CPU cores split between the workers, at most 8 each).
# Raw strings here, parsed defensively in interviews/services/capacity.py.
WHISPER_WORKERS = os.environ.get('WHISPER_WORKERS', '1')
WHISPER_CPU_THREADS = os.environ.get('WHISPER_CPU_THREADS', '0')

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Messages framework
MESSAGE_STORAGE = 'django.contrib.messages.storage.session.SessionStorage'

# ---------------------------------------------------------------------------
# Auth / login
# ---------------------------------------------------------------------------
LOGIN_URL = '/accounts/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/accounts/login/'

# Local mode — for running QuickResume on localhost with no accounts. Instead
# of redirecting anonymous requests to the login page, RequireLoginMiddleware
# auto-authenticates every request as a single local admin user (see
# resume/middleware.py). Never enable this on a host reachable by anyone but
# you — it is an intentional login bypass.
# Public origin used when building shareable resume links, e.g. https://resume.example.com.
# Falls back to the host of the request, which is unreachable from a phone on localhost.
PUBLIC_BASE_URL = os.environ.get('PUBLIC_BASE_URL', '').rstrip('/')

LOCAL_MODE = os.environ.get('LOCAL_MODE', 'False').lower() in ('true', '1', 'yes')
if LOCAL_MODE:
    _non_loopback_hosts = [h for h in ALLOWED_HOSTS if h not in ('localhost', '127.0.0.1')]
    if _non_loopback_hosts:
        raise RuntimeError(
            'LOCAL_MODE bypasses login for every request — refusing to start with '
            'a non-loopback host in ALLOWED_HOSTS: ' + ', '.join(_non_loopback_hosts)
        )

# django-ratelimit — throttles login and the token-authenticated API push
# endpoints (resume.views.job_description_push, govjobs.views.capture).
# Flip off in tests that hit these views many times without needing to
# exercise the rate limit itself.
RATELIMIT_ENABLE = True


def _ratelimit_client_ip(request):
    """The real visitor IP, for django-ratelimit's key='ip' checks.

    request.META['REMOTE_ADDR'] is useless for this: cloudflared connects to
    nginx over a local socket (see the HTTPS/transport section below), so
    REMOTE_ADDR — and nginx's X-Real-IP, which just echoes it — is always
    127.0.0.1 in this deployment. Every visitor would otherwise share one
    rate-limit bucket. Cloudflare's edge sets CF-Connecting-IP to the actual
    client IP on every request that comes through the tunnel, regardless of
    what nginx does, so prefer that and fall back to REMOTE_ADDR for
    local/dev use without a tunnel in front.
    """
    return request.META.get('HTTP_CF_CONNECTING_IP') or request.META.get('REMOTE_ADDR', '')


RATELIMIT_IP_META_KEY = _ratelimit_client_ip

# ---------------------------------------------------------------------------
# HTTPS / transport security
#
# Deployment (see deploy.sh) is: browser -> Cloudflare Tunnel -> nginx
# (127.0.0.1:80, plain HTTP) -> gunicorn (127.0.0.1:8000). TLS is terminated
# at Cloudflare's edge; nginx sets X-Forwarded-Proto so Django knows the
# original request was HTTPS. gunicorn only listens on localhost, so nginx
# is the sole path in — it's safe to trust that header.
# ---------------------------------------------------------------------------
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000  # 1 year
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
X_FRAME_OPTIONS = 'DENY'
SECURE_CONTENT_TYPE_NOSNIFF = True

# ---------------------------------------------------------------------------
# Logging — surveillance state transitions (Company.enrichment_status) need
# to be visible in cron/management-command output for audit purposes.
# ---------------------------------------------------------------------------
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {'class': 'logging.StreamHandler'},
    },
    'loggers': {
        'surveillance': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'govjobs': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'remotejobs': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
