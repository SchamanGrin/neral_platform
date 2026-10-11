# shellcheck shell=bash
# Рецепт пробного проекта стенда (R18 stand-speed): репозиторий PROBE_REPO с Dockerfile в корне — сборка за секунды,
# без скачиваний. Приёмка механизмов стенда идёт на нём, а не на проектах платформы. prepare и check нет.

build() {
  docker build -q -t "neral-e2e/probe:$(git rev-parse --short=12 HEAD)" .
}
