#!/bin/sh
# Полный прогон в контейнере gen: генерация + витрины → независимая сверка сценариев → геометрия карты (том geodata).
# Аргументы передаются генератору: docker compose run --rm gen sh docker/pipeline.sh --seed 7
set -e
python -m aurevia_gen "$@"
python -m aurevia_gen.verify
python -m aurevia_gen.geo_export
