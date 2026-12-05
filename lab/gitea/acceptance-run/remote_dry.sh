#!/usr/bin/env bash
# Воспроизводимый dry-прогон remote.sh (neral_platform#12, блок 8, ревью п.4): без сети/облака/Docker/скачиваний.
# Запускает НАСТОЯЩИЙ remote.sh (копия с подменой только путей /opt/gitea, /home/e2e/c2, /etc/* на временный каталог
# и пропуском venv/pip/pytest_a2 — им нужна сеть) на фейках docker/curl/apt-get/apt-cache/apt-mark/dpkg/systemctl/
# cloud-init/fuser. Внутри — настоящие setup.sh, admin-creds.sh, openssl (самоподписанный SAN на TEST-NET-3), unittest.
# Каждый сценарий: свой чистый state; проверяется итоговый rc, число `admin user create`, отсутствие секретов/IP
# в сохранённых .out и stdout, отсутствие остатков *.raw. Ничего не пишет в git; временный каталог удаляется.
#
#   bash lab/gitea/acceptance-run/remote_dry.sh            # все сценарии, rc 0 — все совпали с ожидаемыми
#   bash lab/gitea/acceptance-run/remote_dry.sh happy tls  # подмножество
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LAB_DIR=$(cd "$HERE/../.." && pwd); GITEA_DIR=$LAB_DIR/gitea
REMOTE=$HERE/remote.sh
IP=203.0.113.9                     # TEST-NET-3: GITEA_HOST для маскирования и SAN
ADMIN=neral-admin
T=$(mktemp -d "${TMPDIR:-/tmp}/c2-dry.XXXXXX") || exit 2
trap 'rm -rf "$T"' EXIT
[[ ${DRY_KEEP:-} == 1 ]] && trap - EXIT     # DRY_KEEP=1 — оставить каталог для разбора (путь печатается в конце)
export PYTHONDONTWRITEBYTECODE=1

# ---------- окружение: дерево (lab/, e2e/ как git archive), фейки, state
mkdir -p "$T/tree/lab/gitea" "$T/tree/lab/scripts" "$T/tree/e2e/stand/a2" "$T/fake" "$T/home/c2" \
         "$T/opt/gitea" "$T/etc/gitea-secrets" "$T/etc/apt/keyrings" "$T/etc/apt/sources.list.d"
: >"$T/tree/e2e/stand/a2/a2.py"
for f in compose.yaml Caddyfile lib.sh setup.sh admin-creds.sh backup.sh restore.sh rehost.sh test_setup_backup_restore.py; do
  cp "$GITEA_DIR/$f" "$T/tree/lab/gitea/" || exit 2
done
cp "$LAB_DIR/scripts/"*.py "$T/tree/lab/scripts/" || exit 2
chmod 700 "$T/etc/gitea-secrets"; touch "$T/etc/timezone" "$T/etc/localtime"
printf '%s\n' "$IP" >"$T/home/c2/host"; printf '%s\n' "$ADMIN" >"$T/home/c2/admin_user"
# setup.sh: только абсолютные пути хоста → временный каталог (сам скрипт и логика не меняются)
sed -e "s#^GITEA_HOME=/opt/gitea#GITEA_HOME=$T/opt/gitea#" -e "s#/etc/gitea-secrets#$T/etc/gitea-secrets#g" \
    -e "s#/etc/apt/keyrings#$T/etc/apt/keyrings#g" -e "s#/etc/apt/sources.list.d#$T/etc/apt/sources.list.d#g" \
    -e "s#/etc/timezone#$T/etc/timezone#g" -e "s#/etc/localtime#$T/etc/localtime#g" "$GITEA_DIR/setup.sh" >"$T/tree/lab/gitea/setup.sh"
# remote.sh: пути хоста → временный каталог; GITEA_SECRETS_DIR для admin-creds.sh; стадии с сетью пропущены
sed -e "s#/opt/gitea#$T/opt/gitea#g" -e "s#/home/e2e/c2#$T/home/c2#g" -e "s#/home/e2e/venv#$T/venv#g" \
    -e "s#^  run venv_create .*#  : \# dry: venv/pip/pytest_a2 пропущены (нужна сеть)#" -e "s#^  run pip_pytest .*#  :#" \
    -e "s#^  run pytest_a2 .*\\\\\$#  : \\\\#" -e "s#^    \"\\\$TREE/e2e/tests/platform/e2e-stand-a2/test_gitea.py\".*#    \\\\#" "$REMOTE" >"$T/remote_dry.sh"
grep -q 'dry: venv/pip/pytest_a2' "$T/remote_dry.sh" || { echo "dry: подмена стадий remote.sh не сработала"; exit 2; }
bash -n "$T/remote_dry.sh" || exit 2

# ---------- фейки (только то, что вызывают remote.sh/setup.sh/admin-creds.sh; остальное — rc 97)
# fake `admin user list` — реальные пробельные столбцы v28.4.0 (не TSV; формат снят на живой ВМ, блок 9)
cat >"$T/fake/docker" <<EOF
#!/usr/bin/env bash
. "\$FAKE_CFG"; echo "docker \$*" >>"\$FAKE_LOG"; cmd=\$1; shift
case "\$cmd" in
  compose) case "\$1" in pull|up) [[ \$FAKE_FAIL == compose_up ]] && exit 1; exit 0 ;; *) exit 97 ;; esac ;;
  exec) [[ \$1 == gitea ]] && shift; [[ \$1 == gitea ]] && shift
    case "\$*" in
      "--config /etc/gitea/app.ini admin user list --admin")
        if [[ \$FAKE_FAIL == admin_two && -e "\$FAKE_STATE/bootstrap.done" ]]; then printf 'ID   Username    Email    IsAdmin\n1    $ADMIN    x    true\n2    other    y    true\n'; exit 0; fi
        if [[ -e "\$FAKE_STATE/bootstrap.done" ]]; then printf 'ID   Username    Email    IsAdmin\n1    $ADMIN    gitea-admin@localhost    true\n'; else printf 'ID   Username    Email    IsAdmin\n'; fi; exit 0 ;;
      "--config /etc/gitea/app.ini admin user create --username $ADMIN --email gitea-admin@localhost --admin --random-password --random-password-length 32 --must-change-password=false --access-token --access-token-name lab-ctl --access-token-scopes all")
        [[ \$FAKE_FAIL == bootstrap ]] && exit 1
        printf "generated random password is 'SYNTHETIC-PASSWORD-DRY-RUN'\nAccess token was successfully created... SYNTHETIC-TOKEN-DRY-RUN\n"; exit 0 ;;
      "--version") [[ \$FAKE_FAIL == version ]] && { echo "Gitea version 28.5.0"; exit 0; }; echo "Gitea version 28.4.0 built with GNU Make"; exit 0 ;;
      *) exit 97 ;;
    esac ;;
  ps) [[ \$FAKE_FAIL == hang_ps ]] && sleep 120; printf 'gitea gitea/gitea:28.4.0-rootless Up 1 min\ngitea-caddy caddy:2.10.2-alpine Up 1 min\n'; exit 0 ;;
  *) exit 97 ;;
esac
EOF
cat >"$T/fake/curl" <<EOF
#!/usr/bin/env bash
echo "curl \$*" >>"\$FAKE_LOG"; . "\$FAKE_CFG"
case "\$*" in
  *download.docker.com*) : >"\$FAKE_DOCKER_ASC"; exit 0 ;;    # сетевой вызов не делается: пустой файл ключа репозитория
  *--cacert*) [[ \$FAKE_FAIL == health_tls ]] && exit 60; exit 0 ;;      # TLS-проверка (этап после setup)
esac
[[ \$FAKE_FAIL == health_local_post ]] && exit 7; exit 0                  # только health-этап remote.sh (setup.sh уже прошёл)
EOF
cat >"$T/fake/cloud-init" <<'EOF'
#!/usr/bin/env bash
. "$FAKE_CFG"; echo "cloud-init $*" >>"$FAKE_LOG"; [[ $FAKE_FAIL == cloud_init ]] && sleep 120; exit 0
EOF
cat >"$T/fake/fuser" <<'EOF'
#!/usr/bin/env bash
echo "fuser $*" >>"$FAKE_LOG"; exit 1
EOF
cat >"$T/fake/apt-get" <<'EOF'
#!/usr/bin/env bash
echo "apt-get $*" >>"$FAKE_LOG"; . "$FAKE_CFG"
[[ $FAKE_FAIL == apt_hang && $1 == update ]] && sleep 300
[[ $FAKE_FAIL == apt_update && $1 == update ]] && { echo "E: Could not connect to mirror" >&2; exit 100; }
[[ $FAKE_FAIL == apt_install && $1 == install ]] && { echo "E: Unable to fetch packages" >&2; exit 100; }
exit 0
EOF
cat >"$T/fake/pip" <<'EOF'
#!/usr/bin/env bash
echo "pip $*" >>"$FAKE_LOG"; exit 0
EOF
for c in apt-cache apt-mark dpkg systemctl; do cat >"$T/fake/$c" <<EOF
#!/usr/bin/env bash
echo "$c \$*" >>"\$FAKE_LOG"; . "\$FAKE_CFG"
case "\$*" in
  "policy docker-ce") [[ \$FAKE_DOCKER_INSTALLED == 1 ]] && echo "docker-ce: 500 https://download.docker.com/linux/ubuntu noble/stable amd64 Packages" ;;
  "madison docker-ce") echo "docker-ce | 5:27.5.1-1~ubuntu.24.04~noble | https://download.docker.com/linux/ubuntu noble/stable amd64 Packages" ;;
  "is-active --quiet docker") [[ \$FAKE_DOCKER_INSTALLED == 1 ]] && exit 0 || exit 3 ;;
  "start docker") exit 0 ;;
  "-s docker-ce") [[ \$FAKE_DOCKER_INSTALLED == 1 ]] && exit 0 || exit 1 ;;
esac
exit 0
EOF
done
chmod +x "$T/fake/"*

# ---------- сценарии: имя | FAKE_FAIL | ожидаемый rc | ожидаемое число `admin user create` | REMOTE_DEADLINE_S (пусто = default)
# Ожидаемые rc — по веткам remote.sh: 10 apt/cloud-init, 11 вход, 12 venv, 13 pytest, 14 unittest, 20 setup1, 21 версия/health/TLS/ps,
# 22 секреты/setup2/admin_list; 143 — внешний SIGTERM (имитируется timeout меньше зависящей стадии).
SCENARIOS=(
  "happy||0|1|"
  "apt_update|apt_update|10|0|"
  "apt_install|apt_install|10|0|"
  "cloud_init_hang|cloud_init|10|0|4"      # бюджет 4 с: зависший cloud-init обрезается остатком бюджета (иначе ждать 300 с)
  "compose_up|compose_up|20|0|"
  "bootstrap|bootstrap|20|1|"
  "health_tls|health_tls|21|1|"
  "version|version|21|1|"
  "admin_two|admin_two|22|1|"
  "hang_ps|hang_ps|21|1|"
  "budget|hang_ps|21|1|6"           # общий deadline 6 с: зависшая стадия обрезана остатком бюджета, а не своими 60 с
  "sigterm|apt_hang|143|0|"         # SIGTERM скрипту во время стадии с открытым .raw: rc 143, .raw удалены (сценарий особый, см. ниже)
)
want=("$@"); [[ ${#want[@]} -gt 0 ]] || want=(all)

export FAKE_CFG="$T/cfg" FAKE_LOG="$T/calls.log" FAKE_STATE="$T/etc/gitea-secrets" FAKE_DOCKER_ASC="$T/etc/apt/keyrings/docker.asc" \
       PATH="$T/fake:$PATH" GITEA_SECRETS_DIR="$T/etc/gitea-secrets"
total=0; bad=0
for sc in "${SCENARIOS[@]}"; do
  IFS='|' read -r name fail exp_rc exp_create deadline <<<"$sc"
  [[ $want == all || " ${want[*]} " == *" $name "* ]] || continue
  total=$((total + 1))
  rm -rf "$T/etc/gitea-secrets" "$T/home/c2/log" "$T/opt/gitea/certs" "$T/opt/gitea/config" "$T/opt/gitea/data" "$T/calls.log" "$T/venv"
  mkdir -p "$T/etc/gitea-secrets"; chmod 700 "$T/etc/gitea-secrets"; touch "$T/calls.log"
  printf 'FAKE_FAIL=%s\nFAKE_DOCKER_INSTALLED=0\n' "$fail" >"$FAKE_CFG"
  t0=$(date +%s)
  if [[ $name == sigterm ]]; then
    # SIGTERM скрипту во время стадии с открытым *.raw: ожидание — rc 143, .raw удалены немедленно, стадия убита
    REMOTE_DEADLINE_S=1200 bash "$T/remote_dry.sh" "$T/tree" >"$T/out.txt" 2>&1 & rpid=$!
    for _ in $(seq 1 240); do [[ -e "$T/home/c2/apt_update.raw" ]] && break; sleep 0.25; done
    raw_during=$(find "$T/home/c2" -name '*.raw' | wc -l); kill -TERM "$rpid"
    for _ in $(seq 1 40); do kill -0 "$rpid" 2>/dev/null || break; sleep 0.25; done
    wait "$rpid"; rc=$?; sleep 0.5
    extra="raw-во-время-стадии=$raw_during(ожидалось 1)"
  else
    REMOTE_DEADLINE_S=${deadline:-1200} timeout --foreground -k 5 300 bash "$T/remote_dry.sh" "$T/tree" >"$T/out.txt" 2>&1; rc=$?
  fi
  el=$(( $(date +%s) - t0 ))
  creates=$(grep -c 'admin user create' "$T/calls.log" || true)
  leaks=$(grep -l 'SYNTHETIC\|'"$IP" "$T/home/c2/"*.out "$T/out.txt" 2>/dev/null | wc -l)
  raws=$(find "$T/home/c2" -name '*.raw' 2>/dev/null | wc -l)
  last_fail=$(grep -E '^FAIL' "$T/out.txt" | tail -1 | cut -c1-70)
  status=OK; [[ $rc == "$exp_rc" && $creates == "$exp_create" && $leaks == 0 && $raws == 0 ]] || { status=BAD; bad=$((bad + 1)); }
  [[ $name == sigterm && $raw_during == 1 ]] || { [[ $name == sigterm ]] && status=BAD; }
  printf '%-16s rc=%-3s (ожидался %-3s) %-3s | %-5ss | admin-create=%s | secret/IP-в-логах=%s | .raw=%s | %s %s\n' \
    "$name" "$rc" "$exp_rc" "$status" "$el" "$creates" "$leaks" "$raws" "$last_fail" "${extra:-}"
done
echo "dry: сценариев $total, расхождений $bad; каталог $T удаляется"
((bad == 0)) || exit 1
