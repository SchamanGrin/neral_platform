# Генератор датасета «Ауревия» (aurevia_gen): данные → витрины → сверка → GeoJSON карты.
# Запуск: docker compose run --rm gen. Кэш OSM (cache/osm) и геометрия (том geodata) подключаются томами.

# Колёса для офлайн-сборки (медленная сеть): положить в docker/wheels или указать GEN_WHEELS_DIR; пусто — PyPI.
FROM scratch AS wheels

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=bind,from=wheels,target=/wheels \
    pip install --no-cache-dir --find-links /wheels -r requirements.txt
COPY config.yaml ./
COPY sql/ sql/
COPY tests/ tests/
COPY docker/pipeline.sh docker/
COPY aurevia_gen/ aurevia_gen/
CMD ["sh", "docker/pipeline.sh"]
