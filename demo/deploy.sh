#!/usr/bin/env bash
# Развёртывание Neral demo platform с нуля: .env (пароли генерируются) → сборка образов → Postgres и web →
# сборка сценариев, у которых ещё нет данных → права роли web. Повторный запуск безопасен: .env и готовые
# данные не трогаются.
#   ./deploy.sh                  все сценарии из scenarios/ (кроме _template)
#   ./deploy.sh aurevia          один сценарий
#   ./deploy.sh [id] --regen     принудительная пересборка данных (Ауревия ~12 мин)
set -euo pipefail
cd "$(dirname "$0")"

# git-хуки репозитория (.githooks): запрет прямых коммитов в main
[ -d .git ] && git config core.hooksPath .githooks

pw() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || true; }
if [ ! -f .env ]; then
  sed "s/^PGPASSWORD=.*/PGPASSWORD=$(pw)/" .env.example > .env
  chmod 600 .env
  echo "Создан .env, пароль базы сгенерирован"
fi
if ! grep -q '^WEB_PGPASSWORD=.' .env; then
  sed -i '/^WEB_PGPASSWORD=/d' .env
  printf '\n# Роль сервиса web (только чтение витрин)\nWEB_PGUSER=neral_web\nWEB_PGPASSWORD=%s\n' "$(pw)" >> .env
  echo "В .env добавлен пароль роли web"
fi

regen=false; only=""
for a in "$@"; do
  case "$a" in
    --regen) regen=true ;;
    *) only="$a" ;;
  esac
done

dc() { docker compose --profile tools "$@"; }
dc build gen web   # образ браузерных тестов e2e (~1,5 ГБ) — отдельно: docker compose --profile tools build e2e
dc up -d --wait postgres

ids=$(if [ -n "$only" ]; then echo "$only"; else dc run --rm --no-deps gen neral list | cut -f1; fi)
has_data() {
  dc exec -T postgres sh -c \
    "psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -tAc \"SELECT 1 FROM platform.scenario WHERE id = '$1' AND built_at IS NOT NULL\"" 2>/dev/null | grep -q 1
}
for id in $ids; do
  if $regen || ! has_data "$id"; then
    echo "Сборка сценария $id"
    dc run --rm gen neral build "$id"
  fi
done
dc run --rm gen neral grant --all
dc up -d --wait web
dc run --rm gen neral smoke --all || echo "ВНИМАНИЕ: дымовая проверка web не пройдена (см. выше)"
port=${WEB_PORT:-$(grep -oP '^WEB_PORT=\K.*' .env || echo 8080)}
echo "Готово: http://localhost:$port/ — список сценариев"
