#!/bin/sh
# Платформенный offline builder frontend BI (запускается ТОЛЬКО в образе neral-lab/bi-builder, lab.sh bi-deploy).
# Платформа выбирает инструменты и их версии (node_modules предустановлены в образе при его сборке), конфиг
# сборки и точки входа — тоже платформенные (build/vite.config.mjs). Из репозитория решения приходят только
# разрешённые исходники (frontend/src, index.html, public) — никакого package.json, vite config, lifecycle-скриптов.
# Сеть в контейнере отключена (--network none), установки нет (ADR-026).
# Код решения исполняется только здесь — в непривилегированном контейнере на ВМ задания, никогда на Trusted.
set -eu
cd /work
tsc --noEmit -p /platform/tsconfig.json
vite build --config /platform/vite.config.mjs --outDir /out --emptyOutDir
test -s /out/index.html
ls /out/assets/*.js >/dev/null 2>&1
