FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONPATH=/app
ARG APT_DEBIAN_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian
ARG APT_SECURITY_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian-security
RUN sed -i \
      -e "s|http://deb.debian.org/debian-security|${APT_SECURITY_MIRROR}|g" \
      -e "s|http://deb.debian.org/debian|${APT_DEBIAN_MIRROR}|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends \
      bubblewrap fonts-noto-cjk libgl1 libgomp1 \
      libreoffice-calc libreoffice-impress libreoffice-writer \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY pyproject.toml README.md ./
COPY app ./app
COPY scripts ./scripts
COPY restart_migrations ./restart_migrations
COPY alembic.restart.ini entrypoint.sh ./
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN pip install --index-url "$PIP_INDEX_URL" ".[restart-files]" \
    && python -c "import app.restart.application; import app.services.keycloak" \
    && mkdir -p /var/lib/rag/restart /var/lib/rag/control /var/lib/rag/backups \
    && chown -R app:app /var/lib/rag /home/app
ENV RESTART_DATA_ROOT=/var/lib/rag/restart RESTART_CONTROL_ROOT=/var/lib/rag/control RESTART_BACKUP_ROOT=/var/lib/rag/backups RESTART_OFFICE_EXECUTABLE=/usr/bin/soffice
USER app
EXPOSE 8000
CMD ["/bin/sh", "/app/entrypoint.sh"]
