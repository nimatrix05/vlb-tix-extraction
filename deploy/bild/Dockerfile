# Bild workflow in one image: bild_service (VLB-TIX visit, images, OCR + word rules, Gemini, findings, JSON export)
# and the run endpoints of api_service (GET /v1/run-book ...). Built from the repository root:
#   cd deploy/bild && docker compose build
# Nothing secret or licensed goes into the image: config.json, the VLB-TIX browser profile, the database, images and
# outputs live in the mounted folder BILD_HOME (see README.md); keys come from environment variables.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore PLAYWRIGHT_BROWSERS_PATH=/ms-playwright BILD_CONTAINER=1

# libatomic1: Playwright's driver (node) needs it; libgl1/libglib2.0-0: OpenCV for RapidOCR; xvfb + x11vnc + novnc/websockify: browser view for the manual VLB-TIX login
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini libatomic1 libgl1 libglib2.0-0 xvfb x11vnc novnc websockify \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# constraints.txt pins every Python package (and with Playwright the Chromium build) to the tested versions
COPY deploy/bild/constraints.txt ./deploy/constraints.txt
COPY pyproject.toml ./
COPY src ./src
RUN pip install -c deploy/constraints.txt ".[vlbtix,gemini,api]" \
 && python -m playwright install --with-deps chromium \
 && rm -rf src build /var/lib/apt/lists/*

COPY config ./config
COPY prompts ./prompts
COPY features ./features
COPY docs/schema ./docs/schema
COPY deploy/bild/config.example.json ./deploy/config.example.json
COPY deploy/bild/entrypoint.sh /usr/local/bin/bild-entrypoint

# user data lives in BILD_HOME (mounted at /bild-home); the app folder only links to it
RUN sed -i 's/\r$//' /usr/local/bin/bild-entrypoint && chmod 755 /usr/local/bin/bild-entrypoint \
 && for d in data outputs logs input batches chatgpt_results; do ln -s /bild-home/$d /app/$d; done \
 && ln -s /bild-home/auth /app/.auth && ln -s /bild-home/config.json /app/config.json \
 && useradd --create-home --uid 10001 app \
 && mkdir -p /bild-home && chown app /bild-home

USER app
EXPOSE 8001 6080
ENTRYPOINT ["tini", "--", "bild-entrypoint"]
CMD ["api"]
