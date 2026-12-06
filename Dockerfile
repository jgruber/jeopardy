FROM python:3.12-slim

# System deps: Pillow (used by qrcode) needs libjpeg/zlib at runtime; the
# wheels bundle them, but keep tini around for sane signal handling.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Sibling packages. See docker-compose.yml → build.additional_contexts.
# The `-e ../lan-peer-python` + `-e ../room-client-python` lines in
# requirements.txt resolve against the pip-install CWD, so the siblings
# must live at /app/<name>. Editable installs leave an .egg-link /
# sys-path entry pointing at the source tree, so the dirs must stay in
# the final image.
COPY --from=lan-peer-python / /app/lan-peer-python/
COPY --from=room-client-python / /app/room-client-python/

WORKDIR /app/jeopardy

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server ./server
COPY templates ./templates
COPY static ./static
COPY run.py .

EXPOSE 8000

ENV PYTHONUNBUFFERED=1 \
    JPARTY_HOST=0.0.0.0 \
    JPARTY_PORT=8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:${JPARTY_PORT}/', timeout=3).status==200 else 1)"

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["sh", "-c", "python run.py --host $JPARTY_HOST --port $JPARTY_PORT"]
