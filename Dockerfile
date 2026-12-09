# syntax=docker/dockerfile:1

# resmon's image.
#
# Four choices here are worth a sentence each, because each of them is a
# mistake people make and then live with:
#
#   - a pinned base tag, not `latest`
#   - dependencies copied and installed BEFORE the source, so editing app.py
#     does not reinstall Flask
#   - a non-root user
#   - gunicorn, not `flask run`
#
FROM python:3.12-slim

# A build argument, passed by CI from the git ref. This is the thread that ties
# a running container back to a commit - without it "which version is on the
# server?" has no answer.
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

# PYTHONUNBUFFERED: without it Python buffers stdout when it is a pipe, which
# is exactly what `docker logs` is. Your logs then appear in bursts, or not at
# all when the container is killed.
# PYTHONDONTWRITEBYTECODE: .pyc files in an image are dead weight.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

# Dependencies first, in their own layer. Docker caches layers by the files
# they touch, so this one is rebuilt only when requirements.txt changes.
# Reverse these two COPY lines and every source edit costs a full pip install.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

# Run as a normal user. Nothing here needs root, and a container process that
# is root is root on the host kernel if it ever escapes its namespace.
RUN useradd --create-home --uid 10001 resmon && chown -R resmon:resmon /app
USER resmon

EXPOSE 8000

# Docker's own liveness probe. Compose and most orchestrators will restart an
# unhealthy container; `docker ps` shows the state. The deployment in section 2
# waits for this to turn healthy instead of sleeping and hoping.
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status==200 else 1)"

# gunicorn, not the Flask development server. The dev server is single-threaded
# and prints a warning telling you exactly this.
#
# --access-logfile - sends access logs to stdout, where `docker logs` can see
# them. Logging to a file inside a container means losing the logs with it.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", \
     "--workers", "2", "--threads", "4", \
     "--access-logfile", "-", "--error-logfile", "-", \
     "app:app"]
