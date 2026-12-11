# syntax=docker/dockerfile:1

# ---------------------------------------------------------------------------
# Frontend build
# ---------------------------------------------------------------------------
FROM node:22-alpine AS frontend

WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------
FROM python:3.13-alpine3.25 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Apply the available Alpine security updates to the base packages, then verify
# the versions that carry the fixes for the CVEs affecting this image:
#   - busybox >= 1.38.0-r9  fixes CVE-2026-140044
#   - musl    >= 1.2.6-r6   fixes CVE-2026-107891
#   - openssl >= 3.5.10-r0  fixes CVE-2026-84785, CVE-2026-84786,
#     CVE-2026-107493, CVE-2026-107494, CVE-2026-120666, CVE-2026-121482,
#     and CVE-2026-124709
# Fail the build rather than publish an image with a vulnerable base package.
ARG BUSYBOX_MIN_VERSION=1.38.0-r9
ARG MUSL_MIN_VERSION=1.2.6-r6
ARG OPENSSL_MIN_VERSION=3.5.10-r0
RUN set -eu; \
    apk upgrade --no-cache; \
    require_min() { \
        pkg="$1"; \
        min="$2"; \
        installed="$(apk info -v "$pkg" | head -n 1 | sed "s/^$pkg-//")"; \
        if [ "$(apk version -t "$installed" "$min")" = "<" ]; then \
            echo "$pkg $installed is older than required $min" >&2; \
            exit 1; \
        fi; \
    }; \
    require_min busybox "$BUSYBOX_MIN_VERSION"; \
    require_min musl "$MUSL_MIN_VERSION"; \
    require_min libssl3 "$OPENSSL_MIN_VERSION"; \
    require_min libcrypto3 "$OPENSSL_MIN_VERSION"

RUN addgroup -S app \
    && adduser -S -G app -h /app -H -s /sbin/nologin app

COPY backend/requirements.txt ./requirements.txt
# pip and setuptools are build-time tools; the application does not use them at
# runtime. Removing them also removes the stale vendored SBOM that Docker Scout
# otherwise treats as installed packages.
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip uninstall -y pip setuptools \
    && rm -rf /usr/local/lib/python3.13/site-packages/pip* \
              /usr/local/lib/python3.13/site-packages/setuptools* \
              /usr/local/lib/python3.13/site-packages/pkg_resources \
              /usr/local/lib/python3.13/site-packages/_distutils_hack \
              /usr/local/lib/python3.13/site-packages/distutils-precedence.pth \
              /usr/local/bin/pip*

COPY backend/app ./app
COPY VERSION ./VERSION
COPY LICENSE ./LICENSE
COPY --from=frontend /frontend/dist ./static

RUN mkdir -p /data \
    && chown -R app:app /app /data

# The database lives here. Declaring the volume also protects data when the
# image is run directly with `docker run` (Docker creates an anonymous volume).
VOLUME ["/data"]

USER app

ENV DATABASE_URL=sqlite:////data/unifi-wifi.db \
    STATIC_DIR=/app/static \
    LICENSE_FILE=/app/LICENSE

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/healthz', timeout=4)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
