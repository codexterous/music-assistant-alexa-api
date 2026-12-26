# The pinned release supplies the same patched Alexa SDK used by the running pilot.
ARG BUILD_FROM=ghcr.io/timlaing/music-assistant-skill:v2026.12.2@sha256:b2e0acd89d30df6a2829581306b8aef4d508b94c28e1349880d06167d6088fc4
FROM $BUILD_FROM

RUN /app/venv/bin/pip install --no-cache-dir gunicorn==26.2.0

# The exporter stages the committed fork source under app/ in this build context.
COPY app/ /app/src/
COPY gunicorn.conf.py /app/gunicorn.conf.py
COPY rootfs /
RUN chmod 0755 /usr/local/bin/entrypoint.sh

ARG DASHBOARD_MUSIC_FIXTURE_BASE=""
ENV DASHBOARD_MUSIC_FIXTURE_BASE=$DASHBOARD_MUSIC_FIXTURE_BASE \
    LOCALE="en-US" \
    MA_HOSTNAME="" \
    PORT="5000" \
    QUIET_HTTP="1" \
    SKILL_HOSTNAME="" \
    SKIP_URL_VALIDATION="false" \
    ENABLE_APL="false" \
    PYTHONFAULTHANDLER="1"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl --fail --silent --output /dev/null "http://localhost:5000/health"
