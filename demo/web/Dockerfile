# Сервис визуализации платформы Neral demo: API (FastAPI) + собранный фронтенд (React, MapLibre) в одном образе.
# Виджеты сценариев (scenarios/<id>/web/widgets) собираются вместе с фронтендом: контекст scenarios подключается
# рядом с web, как в репозитории. Геометрия карты (data/geo) и файлы темы сценариев (scenarios/*/web) не
# запекаются — монтируются томами, их обновление не требует пересборки.

FROM scratch AS scenarios

FROM node:22-alpine AS frontend
WORKDIR /repo/web/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY --from=scenarios . /repo/scenarios/
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NERAL_STATIC_DIR=/app/static \
    NERAL_DATA_DIR=/app/data \
    NERAL_SCENARIOS_DIR=/app/scenarios
WORKDIR /app
COPY api/requirements.txt api/requirements.txt
RUN pip install --no-cache-dir -r api/requirements.txt
COPY api/ api/
COPY --from=frontend /repo/web/frontend/dist static/
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4)"
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "2"]
