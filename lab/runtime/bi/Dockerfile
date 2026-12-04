# Платформенные образы BI ВМ задания (B2, ADR-014): FastAPI API + React/TypeScript frontend (Vite).
# Это инфраструктура визуализации, не решение кейса: встроенный пример — техническая страница «подключение
# к ClickHouse работает» (SELECT 1), без витрин и дашборда.
#
# Два target (собираются рецептом e2e/stand/a2/recipes/lab.sh, шаг build, ИЗ lab/):
#   builder — node + предустановленные фиксированные зависимости платформы (npm ci по lockfile). Им
#             offline-собирается frontend решения (lab.sh bi-deploy: docker run --network none, исходники
#             только по allowlist, без package.json/vite config/lifecycle-скриптов решения).
#   runtime — python + FastAPI: исполняет API решения (фиксированный модуль api/main.py) и отдаёт собранный frontend.
# Оба работают от непривилегированного пользователя bi (uid/gid 10001 — фиксирован, с ним согласованы
# права томов в lab.sh bi-deploy и compose). СБОРКА ОБРАЗОВ — ТОЛЬКО на стенде/ВМ задания, на машине
# владельца запрещена; при деплое и в рантайме установок и сети нет (ADR-026).
#
# КОНТЕКСТ СБОРКИ — каталог lab/ (`docker build -f runtime/bi/Dockerfile .` из lab/), пути COPY начинаются
# с runtime/bi/; тест test_runtime проверяет существование каждого источника относительно lab/.
#
# Lockfile — копия demo/web/frontend/package-lock.json (v3, integrity у всех 147 пакетов; без сети сократить
# его нельзя — integrity выдумывать нельзя), поэтому maplibre-gl/supercluster тоже установятся, но фронтенд
# BI их не импортирует и в сборку не попадут.
FROM node:22-alpine AS builder
ENV NODE_ENV=production
WORKDIR /platform
# платформенный конфиг сборки: tsc + vite (без конфига решения); node_modules — только здесь, при сборке образа
COPY runtime/bi/frontend/package.json runtime/bi/frontend/package-lock.json ./
# npm ci ставит ровно lockfile (integrity проверяется); это доверенный платформенный образ, lifecycle-скрипты
# зависимостей (esbuild postinstall-проверка бинарника) нужны для корректной сборки
RUN npm ci --no-audit --no-fund
COPY runtime/bi/build/ /platform/build/
COPY runtime/bi/build.sh /platform/build.sh
RUN chmod 755 /platform/build.sh \
    && addgroup -g 10001 -S bi && adduser -u 10001 -S -G bi -h /work -s /sbin/nologin bi \
    && mkdir -p /work /out && chown bi:bi /work /out
# нейтральный пример платформы собирается тем же build.sh, что и решение (здесь — от root, при сборке образа;
# его статика переходит в runtime как default). /work очищается: решение монтируется сюда при bi-deploy.
COPY runtime/bi/frontend/src/ /work/src/
COPY runtime/bi/frontend/index.html /work/index.html
RUN /platform/build.sh && rm -rf /work/src /work/index.html && chown bi:bi /work /out
USER bi
WORKDIR /work
ENTRYPOINT ["/platform/build.sh"]

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BI_STATIC_DIR=/solution/static \
    BI_FALLBACK_STATIC_DIR=/app/static \
    BI_SOLUTION_DIR=/solution \
    BI_HOST=0.0.0.0 \
    BI_PORT=8090
WORKDIR /app
COPY runtime/bi/requirements.txt requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 bi && useradd --system --gid bi --uid 10001 --home-dir /app bi
COPY --chown=bi:bi runtime/bi/api/ api/
# нейтральный пример — статика в образе; она же fallback, пока в томе решения нет static/ (до первого bi-deploy)
COPY --from=builder --chown=bi:bi /out/ /app/static/
USER bi
EXPOSE 8090
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=4)"
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1"]
