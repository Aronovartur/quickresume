FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN addgroup --system quickresume \
    && adduser --system --ingroup quickresume --home /app quickresume

# libpango/libpangoft2 pull in HarfBuzz, Fontconfig, and GObject as apt
# dependencies — the full set WeasyPrint dlopen()s at import time for PDF
# generation. python:3.13-slim doesn't ship any of this.
#
# The fonts are not optional decoration. With none installed, WeasyPrint falls
# back to whatever fontconfig happens to offer and embeds it under a custom
# CMap that pdfminer cannot decode — which silently cost the ATS parse check
# 97% of every generated resume's text, and mangled ligatures ("workflows"
# extracting as "work<fl>ows") for any other parser reading the file.
# fonts-liberation is metric-compatible with the Helvetica/Arial the resume CSS
# asks for, so this also makes the rendered output match what the stylesheet
# intends rather than an arbitrary fallback.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libpango-1.0-0 libpangoft2-1.0-0 \
        fonts-liberation fonts-dejavu-core fontconfig \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

# requirements-transcription.txt is the local speech-to-text engine (faster-whisper)
# for Interviews. It runs inside the app's own background worker, so it belongs in
# this image; the model itself downloads on first use into MEDIA_ROOT.
COPY requirements.txt requirements-transcription.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt -r requirements-transcription.txt

COPY . .
RUN chmod +x /app/docker/entrypoint.sh \
    && mkdir -p /app/staticfiles /app/media/resumes /app/media/cover_letters \
    && chown -R quickresume:quickresume /app

USER quickresume

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["gunicorn", "--workers", "3", "--timeout", "360", "--bind", "0.0.0.0:8000", "--access-logfile", "-", "--error-logfile", "-", "quickresume.wsgi:application"]
