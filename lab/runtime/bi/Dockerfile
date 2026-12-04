# Платформенный образ BI ВМ задания (B2, ADR-014): FastAPI API + собранный нейтральный фронтенд
# (React + TypeScript, Vite). Это инфраструктура визуализации, не решение кейса: единственная страница —
# технический пример «подключение к ClickHouse работает» (SELECT 1), без витрин и дашборда.
#
# СБОРКА — ТОЛЬКО на стенде/ВМ задания (рецепт e2e/stand/a2/recipes/lab.sh, шаг build), на машине
# владельца — запрещено. Все npm/pip зависимости — фиксированные версии, ставятся здесь; при деплое и в
# рантайме установок и сети нет (ADR-026). Контейнер работает от непривилегированного пользователя bi.
#
# Lockfile — копия demo/web/frontend/package-lock.json (v3, integrity у всех 147 пакетов; без сети сократить
# его нельзя — integrity выдумывать нельзя), поэтому maplibre-gl/supercluster тоже установятся, но фронтенд
# BI их не импортирует и в сборку они не попадут. Кандидатский фронтенд (позже, отдельный блок) должен
# собираться offline внутри этого образа из уже установленных node_modules — без установки пакетов
# и без исполнения package lifecycle-скриптов репозитория решения.
FROM node:22-alpine AS frontend
WORKDIR /build
COPY bi/frontend/package.json bi/frontend/package-lock.json ./
# npm ci ставит ровно lockfile (integrity проверяется); это доверенный платформенный образ, lifecycle-скрипты
# зависимостей (esbuild postinstall-проверка бинарника) нужны для корректной сборки
RUN npm ci --no-audit --no-fund
COPY bi/frontend/ ./
RUN npm run build

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BI_STATIC_DIR=/app/static \
    BI_HOST=0.0.0.0 \
    BI_PORT=8090
WORKDIR /app
COPY bi/requirements.txt requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && groupadd --system bi && useradd --system --gid bi --home-dir /app bi
COPY --chown=bi:bi bi/api/ api/
COPY --from=frontend --chown=bi:bi /build/dist/ static/
USER bi
EXPOSE 8090
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=4)"
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1"]
