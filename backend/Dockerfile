FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SHADOWCAST_DATA_DIR=/var/lib/shadowcast

WORKDIR /app

RUN groupadd --gid 10001 shadowcast \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin shadowcast \
    && mkdir -p /var/lib/shadowcast \
    && chown 10001:10001 /var/lib/shadowcast \
    && chmod 0700 /var/lib/shadowcast

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=root:shadowcast app ./app
RUN chmod -R a=rX /app/app

USER 10001:10001

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
