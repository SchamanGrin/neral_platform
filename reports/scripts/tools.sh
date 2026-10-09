#!/usr/bin/env bash
# Служебные цели: pin — закрепить сторонние образы по digest (запрашивает реестр, по команде владельца).
set -Eeuo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

pin_file() { # tag → tag@sha256 для image:, FROM и IMG_*= без digest
  local file=$1 ref digest esc
  sed -nE -e 's/^[[:space:]]*image: ([^ @"]+)[[:space:]]*$/\1/p' -e 's/^FROM ([^ @]+)( AS .*)?$/\1/p' \
    -e 's/^IMG_[A-Z0-9]+=([^ @]+)$/\1/p' "$file" | sort -u | while read -r ref; do
    [[ $ref == neral-reports/* || $ref == *'$'* ]] && continue
    digest=$(docker buildx imagetools inspect "$ref" | awk '/^Digest:/ {print $2; exit}')
    [[ $digest == sha256:* ]] || die "digest для $ref не получен"
    esc=${ref//./\\.}
    sed -i -E "s#([ =])${esc}( |\$)#\\1${ref}@${digest}\\2#" "$file"
    info "$file: $ref@$digest"
  done
}

case ${1:-} in
  pin) for f in compose.yaml compose.local.yaml Dockerfile scripts/images.sh; do
    [[ -f $ROOT/$f ]] && pin_file "$ROOT/$f"
  done ;;
  *) die "использование: $0 pin" ;;
esac
