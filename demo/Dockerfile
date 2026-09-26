# Образ генератора платформы: библиотеки + neral_core. Сценарии (scenarios/) монтируются томом из репозитория —
# новый или изменённый сценарий не требует пересборки образа. Запуск: docker compose run --rm gen neral build <id>.

# Колёса для офлайн-сборки (медленная сеть): положить в docker/wheels или указать GEN_WHEELS_DIR; пусто — PyPI.
FROM scratch AS wheels

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NERAL_REPO=/app \
    PYTHONPATH=/app:/app/core
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=bind,from=wheels,target=/wheels \
    pip install --no-cache-dir --find-links /wheels -r requirements.txt
COPY pytest.ini ./
COPY core/ core/
COPY scenarios/ scenarios/
RUN printf '#!/bin/sh\nexec python -m neral_core "$@"\n' > /usr/local/bin/neral && chmod +x /usr/local/bin/neral
CMD ["neral", "list"]
