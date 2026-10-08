#!/usr/bin/env bash
# Разовое скачивание сторонних файлов визуала отчёта (команда владельца): сборки Vega / Vega-Lite / vega-embed
# и шрифт Golos Text (OFL, кириллица). Файлы кладутся в neral_reports/render/vendor/ (в составе модуля), версии и sha256 — в vendor/VERSIONS.txt.
# Повторный запуск с теми же версиями даёт те же файлы: версии закрепляются в VERSIONS.txt и передаются аргументами.
#   scripts/fetch-vendor.sh                      — последние версии из npm
#   VEGA=6.2.0 VEGA_LITE=6.4.3 ... scripts/fetch-vendor.sh — закреплённые
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/neral_reports/render/vendor"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

pkgs=("vega@${VEGA:-latest}" "vega-lite@${VEGA_LITE:-latest}" "vega-embed@${VEGA_EMBED:-latest}"
      "@fontsource/golos-text@${GOLOS:-latest}")

echo "▶ npm pack: ${pkgs[*]}"
(cd "$TMP" && npm pack --silent "${pkgs[@]}" >/dev/null)

mkdir -p "$OUT/js" "$OUT/fonts"
for t in "$TMP"/*.tgz; do
  d="$TMP/$(basename "$t" .tgz)"
  mkdir -p "$d" && tar -xzf "$t" -C "$d"
done

cp "$TMP"/vega-[0-9]*/package/build/vega.min.js "$OUT/js/"
cp "$TMP"/vega-lite-[0-9]*/package/build/vega-lite.min.js "$OUT/js/"
cp "$TMP"/vega-embed-[0-9]*/package/build/vega-embed.min.js "$OUT/js/"
for w in 400 500 600 700; do
  for sub in cyrillic latin; do
    cp "$TMP"/fontsource-golos-text-*/package/files/golos-text-$sub-$w-normal.woff2 "$OUT/fonts/"
  done
done
cp "$TMP"/fontsource-golos-text-*/package/LICENSE "$OUT/fonts/OFL-golos-text.txt" 2>/dev/null || true

{
  echo "# Сторонние файлы визуала — скачаны $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  for t in "$TMP"/*.tgz; do echo "package $(basename "$t" .tgz)"; done
  echo
  (cd "$OUT" && find js fonts -type f | sort | xargs sha256sum)
} > "$OUT/VERSIONS.txt"

du -sh "$OUT"
cat "$OUT/VERSIONS.txt"
