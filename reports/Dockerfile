# Образ сервиса отчётов (R30): Python 3.14 slim, пакеты — из колёс по хэшам (requirements.lock), браузер
# chrome-headless-shell закреплённой сборки (build/, scripts/chrome.sh) — только для проверки раскладки в worker.
# Процессы: reports-service migrate | api | worker; пользователь не root; версия = тег сборки (REPORTS_TAG).
# Сборка — make build (по команде владельца или в CI).
FROM python:3.14-slim@sha256:f85c5697265c178cc6887276c55fe16cf3d14ca35c3df6a5eab3b360534a55d2

# Библиотеки chrome-headless-shell (по ldd сборки) и запасной шрифт; версии — из закреплённой основы образа
# hadolint ignore=DL3008
RUN apt-get update \
 && apt-get install -y --no-install-recommends libnss3 libnspr4 libglib2.0-0t64 libatk1.0-0t64 \
      libatk-bridge2.0-0t64 libatspi2.0-0t64 libdbus-1-3 libx11-6 libxcb1 libxcomposite1 libxdamage1 libxext6 \
      libxfixes3 libxrandr2 libxkbcommon0 libgbm1 libexpat1 libudev1 libasound2t64 fontconfig fonts-liberation \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --no-compile --require-hashes --only-binary=:all: -r /tmp/requirements.lock \
 && rm /tmp/requirements.lock

COPY build/chrome-headless-shell-linux64 /opt/chrome-headless-shell
WORKDIR /app
COPY neral_reports ./neral_reports
COPY neral_reports_service ./neral_reports_service
COPY migrations ./migrations
COPY service ./service
RUN printf '#!/usr/local/bin/python\nimport sys\nfrom neral_reports_service.cli import main\nsys.exit(main())\n' \
      >/usr/local/bin/reports-service \
 && chmod 755 /usr/local/bin/reports-service \
 && useradd --system --uid 10001 --home-dir /home/reports --create-home reports

ARG VERSION=dev
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    REPORTS_VERSION=${VERSION} REPORTS_CHROME=/opt/chrome-headless-shell/chrome-headless-shell \
    REPORTS_ARTIFACTS_DIR=/tmp/reports-artifacts
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=3 CMD ["reports-service", "healthcheck"]
ENTRYPOINT ["reports-service"]
CMD ["api"]
