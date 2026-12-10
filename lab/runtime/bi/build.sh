#!/bin/sh
# Платформенный offline builder frontend BI (запускается ТОЛЬКО в образе neral-lab/bi-builder, lab.sh bi-deploy
# и сборка нейтрального примера в Dockerfile).
# Платформа выбирает инструменты и их версии (node_modules предустановлены в образе при его сборке), конфиг
# сборки и точки входа — тоже платформенные (build/vite.config.mjs). Из репозитория решения приходят только
# разрешённые исходники (frontend/src, index.html, public) — никакого package.json, vite config, lifecycle-скриптов.
# Сеть в контейнере отключена (--network none), установки нет (ADR-026).
# Код решения исполняется только здесь — в непривилегированном контейнере на ВМ задания, никогда на Trusted.
#
# Аргументы (только платформа):
#   $1 — каталог исходников (по умолчанию /work/src-ro: bind ro либо копия в образе); в нём index.html, src/, public/
#   $2 — каталог результата OUT_DIR (по умолчанию /out). vite пишет сюда (--emptyOutDir разрешает каталог вне root).
# Исходники копируются в рабочий каталог образа /work (writable, принадлежит bi): туда же кладётся symlink
# node_modules → /platform/node_modules, поэтому импорты пакетов из src/ разрешаются в предустановленные
# зависимости образа (у решения своего node_modules нет и быть не может). tsc и vite вызываются прямыми путями
# из node_modules образа — npm script решения не используется, PATH не зависит от образа; конфиги — /platform/build/
# (туда их кладёт Dockerfile). Vite root = /work: index.html платформенный по структуре (script src=/src/main.tsx),
# других входов нет.
# tsc: `include` в tsconfig разрешается относительно КАТАЛОГА tsconfig, а не cwd, поэтому конфиг копируется в
# /work/tsconfig.json (include: ["src"] → /work/src), а не вызывается как -p /platform/build/tsconfig.json
# (это дало бы /platform/build/src — пустой набор файлов и typecheck вхолостую; дефект круга 2).
set -eu
SRC=${1:-/work/src-ro}
OUT=${2:-/out}
NODE=/platform/node_modules/.bin
rm -rf /work/src /work/public /work/index.html /work/tsconfig.json
cp -R "$SRC/." /work/
cp /platform/build/tsconfig.json /work/tsconfig.json
ln -sfn /platform/node_modules /work/node_modules
cd /work
test -s index.html
test -d src
"$NODE/tsc" --noEmit -p /work/tsconfig.json
"$NODE/vite" build --config /platform/build/vite.config.mjs --outDir "$OUT" --emptyOutDir
test -s "$OUT/index.html"
ls "$OUT"/assets/*.js >/dev/null 2>&1
