FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TMPDIR=/tmp

WORKDIR /app

# Create dedicated non-root runtime user with fixed numeric UID/GID
RUN groupadd --gid 10001 diferencia \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin diferencia

# Install dependencies strictly at image build time (never at container startup)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code read-only to the non-root runtime user
COPY --chown=root:diferencia app.py /app/app.py
RUN chmod 0440 /app/app.py && chmod 0555 /app

USER 10001:10001

EXPOSE 8080 8060
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).read()"]

CMD ["python", "/app/app.py"]
