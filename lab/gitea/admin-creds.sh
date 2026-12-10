#!/usr/bin/env bash
# Адресное удаление ВРЕМЕННОЙ копии admin-пароля/токена с ВМ gitea (neral_platform#12 блок 3).
# После bootstrap (setup.sh) пароль и токен лежат в /etc/gitea-secrets; они должны быть перенесены на lab-ctl
# защищённым способом (README) — и только тогда удаляются здесь. Скрипт ничего не читает и не печатает:
#   admin-creds.sh status          -> какие временные файлы ещё есть (только имена)
#   admin-creds.sh forget --yes    -> удалить ровно admin-password и admin-token (иначе rc 1, ничего не делает)
# Не трогает .admin-create.intent (снимает оператор) и ПОСТОЯННЫЙ маркер bootstrap.done — без маркера setup повторил бы bootstrap.
set -euo pipefail
exec </dev/null
SECRETS=${GITEA_SECRETS_DIR:-/etc/gitea-secrets}
# bootstrap.done — постоянный несекретный маркер, НЕ удаляется (иначе setup повторил бы bootstrap)
files=("$SECRETS/admin-password" "$SECRETS/admin-token")
cmd=${1:-}
case $cmd in
  status)
    for f in "${files[@]}"; do [[ -e $f ]] && echo "на ВМ: $(basename "$f")" || echo "нет на ВМ: $(basename "$f")"; done
    [[ -e $SECRETS/.admin-create.intent ]] && echo "ВНИМАНИЕ: есть .admin-create.intent — bootstrap не подтверждён"
    exit 0    # `status` только сообщает: без intent последняя [[ ]] даёт rc 1 под set -e (дефект, найден dry-прогоном acceptance-run)
    ;;
  forget)
    [[ ${2:-} == --yes ]] || { echo "нужно явное --yes: пароль/токен должны быть уже сохранены на lab-ctl" >&2; exit 1; }
    for f in "${files[@]}"; do
      [[ -f $f && ! -L $f ]] || continue
      rm -f -- "$f"
    done
    for f in "${files[@]}"; do [[ -e $f ]] && { echo "не удалось удалить $(basename "$f")" >&2; exit 1; }; done
    echo "временные admin-password/admin-token удалены с ВМ"
    ;;
  *)
    echo "использование: admin-creds.sh status | admin-creds.sh forget --yes" >&2; exit 1
    ;;
esac
