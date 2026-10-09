#!/usr/bin/env bash
# Браузер образа (R30): chrome-headless-shell закреплённой сборки Chrome for Testing → build/chrome-headless-shell-linux64.
# Источник — кэш Playwright на машине (без сети), иначе архив Chrome for Testing (скачивание ~110 МБ — в CI или по
# команде владельца). Целостность — sha256 исполняемого файла; та же сборка, что у сквозных тестов страниц.
set -Eeuo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

CHROME_VERSION=151.0.7922.34
CHROME_SHA256=e11fc9ce65c96313476f7ee9844b6fb6a9220fb048693cfe9eee00acf4170a9f
OUT=$ROOT/build/chrome-headless-shell-linux64
URL=https://storage.googleapis.com/chrome-for-testing-public/$CHROME_VERSION/linux64/chrome-headless-shell-linux64.zip

ok() { [[ -x $1/chrome-headless-shell ]] && sha256sum "$1/chrome-headless-shell" | grep -q "^$CHROME_SHA256 "; }

ok "$OUT" && exit 0
rm -rf "$OUT"
mkdir -p "$ROOT/build"
for d in "$HOME"/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64; do
  if ok "$d"; then
    cp -a "$d" "$OUT"
    info "браузер $CHROME_VERSION — из кэша Playwright: $d"
    exit 0
  fi
done
[[ ${CHROME_DOWNLOAD:-0} == 1 ]] ||
  die "нет chrome-headless-shell $CHROME_VERSION в кэше Playwright; скачать ~110 МБ: CHROME_DOWNLOAD=1 make build (по команде владельца)"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -fsSL --retry 3 -o "$work/chrome.zip" "$URL"
python3 -m zipfile -e "$work/chrome.zip" "$work"
chmod +x "$work/chrome-headless-shell-linux64/chrome-headless-shell"
ok "$work/chrome-headless-shell-linux64" || die "sha256 chrome-headless-shell не совпал с закреплённым ($CHROME_VERSION)"
mv "$work/chrome-headless-shell-linux64" "$OUT"
info "браузер $CHROME_VERSION скачан: $OUT"
