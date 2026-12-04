# Control-plane image. Single-stage on purpose: the runtime is pure Python with
# wheels for every dependency (psycopg[binary], uvicorn[standard]), so a build
# stage would only add surface. Runs as an unprivileged user; the App private
# keys and .env are mounted by Compose, never baked in.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2
# MALLOC_ARENA_MAX: the API serves its sync endpoints, outbox runs and loops
# from some forty threads, and glibc gives each thread its own malloc arena
# (up to eight per core) that keeps the peak of every large, short-lived
# allocation (job packets, GitHub bodies, event pages) instead of returning
# it. Resident memory ratcheted from ~60 MB idle to the 320 MB cgroup ceiling
# and the kernel killed the process twice on 2026-10-20 (control C76). Two
# arenas bound that growth; the scheduler logs the resident size every ten
# minutes so the slope stays visible.

RUN useradd --create-home --uid 10001 atc
WORKDIR /srv/atc

COPY requirements.lock ./
RUN pip install --require-hashes --no-deps -r requirements.lock

COPY atc ./atc
COPY db ./db

USER atc
EXPOSE 8000

# `atc.serve` runs uvicorn with the plane's JSON logging (atc.logconfig) and
# the access log off: uvicorn's access line includes the query string, which on
# /auth/github/callback carries the OAuth code and state (D25). Caddy writes the
# access log instead, without query strings. One worker on the alpha e2-micro;
# ATC_WEB_CONCURRENCY raises it when the VM grows. No gunicorn: Compose's
# restart policy is the supervisor.
CMD ["python", "-m", "atc.serve"]
