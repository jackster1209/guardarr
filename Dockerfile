FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 GUARDARR_DB=/config/guardarr.db
WORKDIR /opt/guardarr
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 1000 guardarr \
    && useradd --uid 1000 --gid 1000 --no-create-home guardarr \
    && install -d -m 0750 -o 1000 -g 1000 /config
COPY app/ app/
USER 1000:1000
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD ["python", "-c", "from urllib.request import urlopen; import sys; sys.exit(urlopen('http://127.0.0.1:8787/healthz', timeout=3).status != 200)"]
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8787", "--workers", "1", "--no-proxy-headers", "--no-access-log"]
