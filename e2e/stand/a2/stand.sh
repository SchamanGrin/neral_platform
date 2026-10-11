#!/usr/bin/env bash
# Стенд прогонов этапа 5 на временной ВМ A2: создать ВМ, доставить ветки, собрать, прогнать тесты задачи, регрессию и
# проверки проекта одновременно, привезти итоги, удалить ВМ. Спека — корневой tasks/e2e-stand-a2/spec.md; README.md рядом.
#
#   stand.sh run --task <задача> --repo <репо>=<ветка> [--repo …] --tests <ветка neral-e2e>
#                [--task-tests <путь>] [--regression <проект>,…|''] [--no-check] [--flavor m1.2medium] [--ttl 3h]
#                [--ready-timeout 600] [--reconnects 5] [--out <каталог>] [--live-env <файл>] [-- <аргументы pytest задачи>]
#   stand.sh infra | reap | status
#
# Коды: 0 — всё зелёное; 1 — красные тесты или проверки; 2 — ошибка стенда; 3 — ВМ не удалена; 130/143 — прерван.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
E2E_TREE=$(cd "$HERE/../.." && pwd)
# корень рабочего каталога — над основным деревом neral-e2e (копия ветки может лежать в wt/)
ROOT=$(cd "$(git -C "$E2E_TREE" rev-parse --path-format=absolute --git-common-dir)/../.." && pwd)
export E2E_REPO=${E2E_REPO:-$E2E_TREE}
export REPORTS_REPO=${REPORTS_REPO:-$ROOT/reports}
export GW_REPO=${GW_REPO:-${GATEWAY_REPO:-$ROOT/gw}}
export DEVOPS_REPO=${DEVOPS_REPO:-$ROOT/devops}
export DEMO_REPO=${DEMO_REPO:-$ROOT/demo}

A2() { python3 -I "$HERE/a2.py" "$@"; }
ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
say() { printf '%s\n' "$*" >&2; }
die() { say "stand: $*"; exit 2; }

repo_path() {
  case $1 in
    reports) echo "$REPORTS_REPO" ;;
    gw) echo "$GW_REPO" ;;
    devops) echo "$DEVOPS_REPO" ;;
    demo) echo "$DEMO_REPO" ;;
    e2e) echo "$E2E_REPO" ;;
    *) return 1 ;;
  esac
}

ttl_minutes() {
  case $1 in
    *h) echo $((${1%h} * 60)) ;;
    *m) echo "${1%m}" ;;
    *[!0-9]* | '') return 1 ;;
    *) echo "$1" ;;
  esac
}

# ---------- итоги и журнал шагов
OUT='' STATE='' VM_NAME='' IP='' MASK_SED=''

# журнал стенда: строка — в stand.log и в терминал
sl() {
  local line
  line=$(mask <<<"$*")
  printf '%s\n' "$line" >&2
  [[ -n $OUT ]] && printf '%s\n' "$line" >>"$OUT/stand.log"
}
step() { sl "== $(ts) $1 $2${3:+ $3}"; }

# данные окружения ВМ (адреса, id облака) не выходят в вывод и итоги (A7)
mask() {
  if [[ -n $MASK_SED ]]; then sed -u "$MASK_SED"; else cat; fi
}
build_mask() {
  local v s=''
  [[ -s $STATE/mask ]] || return 0
  while IFS= read -r v; do
    v=$(printf '%s' "$v" | sed 's/[.[\*^$/]/\\&/g')
    s+="s/$v/[vm]/g;" # без угловых скобок: маска попадает и в task.xml
  done <"$STATE/mask"
  MASK_SED=$s
}

# платный прогон (--live-env): из файла берутся только LLM_* и E2E_LIVE_*, на ВМ — с правами 600; ключи и адреса
# (*KEY, *TOKEN, *SECRET, *PASSWORD, *URL) — в маску вывода
live_env_lines() {
  sed -n -E "s/^(export +)?((LLM|E2E_LIVE)_[A-Z0-9_]*)=([\"']?)(.*)\\4[[:space:]]*\$/\\2=\\5/p" "$LIVE_ENV"
}

# ---------- ssh к ВМ: свой known_hosts прогона, accept-new (R4)
SSH_OPTS=()
ssh_init() {
  local keys key
  keys=$(sed -n 's/^KEYS_DIR=//p' "$(inventory_file)")
  key=$(sed -n 's/^VM_KEY_FILE=//p' "$(inventory_file)")
  SSH_OPTS=(-i "$keys/$key" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 -o ConnectionAttempts=6
    -o UserKnownHostsFile="$STATE/known_hosts" -o GlobalKnownHostsFile="$STATE/known_hosts"
    -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o LogLevel=ERROR)
}
inventory_file() { echo "${A2_TEST_INVENTORY:-$DEVOPS_REPO/servers/a2-test/inventory.env}"; }
vm() { ssh "${SSH_OPTS[@]}" "e2e@$IP" "$@"; }

# секунд до конца срока жизни ВМ (R5): срок — жёсткий предел прогона
left() { echo $((DEADLINE - $(date +%s))); }

# шаг на ВМ: вывод — в терминал и итоги steps/<шаг>.log, предел — срок жизни минус 2 мин
remote_step() {
  local name=$1
  shift
  local lim=$(($(left) - 120))
  ((lim > 0)) || { sl "срок жизни ВМ истекает — шаг $name не начат"; return 2; }
  mkdir -p "$OUT/steps"
  timeout --foreground "$lim" ssh "${SSH_OPTS[@]}" "e2e@$IP" "$@" 2>&1 | mask | tee -a "$OUT/steps/$name.log" | sed -u "s/^/  [$name] /" >&2
  local rc=${PIPESTATUS[0]}
  if ((rc != 0)); then
    sl "шаг $name: код $rc; хвост лога:"
    tail -n 20 "$OUT/steps/$name.log" | sed 's/^/  | /' >&2
  fi
  return "$rc"
}

recipe_file() { echo "$HERE/recipes/$1.sh"; }
recipe_has() { bash -c '. "$1"; declare -F "$2" >/dev/null' _ "$(recipe_file "$PROJECT")" "$1"; }

# ---------- удаление и итоги: рубеж 1 (R5)
RESULT=2 SIG_CODE='' CLEANED='' SETS_STARTED='' DEL_FAILED=''
cleanup() {
  [[ -n $CLEANED ]] && return
  CLEANED=1
  trap '' INT TERM HUP
  if [[ -n $STATE && -s $STATE/id ]]; then
    if [[ -n $IP ]]; then
      step collect start
      [[ -n $SETS_STARTED ]] && timeout --foreground 60 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'sudo systemctl stop e2e-sets 2>/dev/null; true' >/dev/null 2>&1
      timeout --foreground 120 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'bash run/stand/remote/remote.sh info' >/dev/null 2>&1
      local rc
      timeout --foreground 300 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'tar czf - -C run/out .' 2>/dev/null | tar xzf - -C "$OUT" 2>/dev/null
      rc=${PIPESTATUS[0]}
      step collect end "$rc"
    fi
    step delete start
    if A2 delete "$STATE" 2>&1 | mask | sed 's/^/  /' >&2; then
      step delete end 0
    else
      step delete end 3
      DEL_FAILED=1
      sl "ВМ $VM_NAME не удалена — \`stand.sh reap\` или владелец"
    fi
  fi
  finish_out
  [[ -n $STATE ]] && rm -rf "$STATE"
}

# итоги прогона: убрать данные окружения из привезённых файлов, вывести сводку
finish_out() {
  [[ -n $OUT && -d $OUT ]] || return 0
  if [[ -n $MASK_SED ]]; then
    find "$OUT" -type f \( -name '*.log' -o -name '*.xml' -o -name '*.txt' -o -name codes -o -name vm -o -name shas \) \
      -exec sed -i "$MASK_SED" {} +
  fi
}

final_code() {
  if [[ -n $DEL_FAILED ]]; then echo 3
  elif [[ -n $SIG_CODE ]]; then echo "$SIG_CODE"
  else echo "$RESULT"; fi
}

on_exit() {
  cleanup
  local code
  code=$(final_code)
  [[ -n $OUT ]] && sl "итог: код $code; итоги — $OUT"
  exit "$code"
}
# во время `read -t` выход из ловушки роняет bash (longjmp): там выход откладывается до возврата read
STREAMING=''
on_signal() {
  SIG_CODE=$1
  sl "прерывание (сигнал, код $1): сбор итогов и удаление ВМ"
  [[ -n $STREAMING ]] && return
  exit "$1"
}

# ---------- поток наборов с переподключением (R6)
DONE=''
stream_sets() {
  local seen=0 n=0 idle=0 line fd spid rc
  STREAMING=1
  while :; do
    exec {fd}< <(ssh "${SSH_OPTS[@]}" "e2e@$IP" "tail -n +$((seen + 1)) -F run/live.log 2>/dev/null")
    spid=$!
    while :; do
      [[ -z $SIG_CODE ]] && IFS= read -r -t 15 -u "$fd" line
      rc=$?
      if [[ -n $SIG_CODE ]]; then
        STREAMING=''
        exec {fd}<&-
        kill "$spid" 2>/dev/null
        exit "$SIG_CODE"
      fi
      if ((rc == 0)); then
        idle=0
        seen=$((seen + 1))
        on_line "$line"
        [[ -n $DONE ]] && break
      else
        ((rc > 128)) || break # EOF: соединение оборвано
        # запасной признак конца: юнит наборов завершился, а строки конца нет (раз в минуту тишины)
        idle=$((idle + 1))
        if ((idle % 4 == 0)); then
          timeout --foreground 30 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'systemctl is-active --quiet e2e-sets' >/dev/null 2>&1
          if (($? == 3)); then
            sl "юнит наборов завершился без строки конца"
            DONE=1
            break
          fi
        fi
        if (($(left) <= 120)); then
          exec {fd}<&-
          kill "$spid" 2>/dev/null
          sl "срок жизни ВМ истекает через 2 мин — тесты прерваны"
          STREAMING=''
          return 2
        fi
      fi
    done
    exec {fd}<&-
    kill "$spid" 2>/dev/null
    wait "$spid" 2>/dev/null
    [[ -n $DONE ]] && { STREAMING=''; return 0; }
    n=$((n + 1))
    if ((n > RECONNECTS)); then
      sl "связь с ВМ потеряна: переподключений $RECONNECTS исчерпано"
      STREAMING=''
      return 2
    fi
    sl "== $(ts) reconnect $n"
    sleep 5
    [[ -n $SIG_CODE ]] && { STREAMING=''; exit "$SIG_CODE"; }
  done
}
on_line() {
  local re='^== EVENT ([a-z]+) (start|end)( (-?[0-9]+))?$'
  if [[ $1 == '== EVENT all done' ]]; then
    DONE=1
  elif [[ $1 =~ $re ]]; then
    step "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "${BASH_REMATCH[4]}"
  else
    mask <<<"$1" >&2
  fi
}

# ---------- run
cmd_run() {
  local TASK='' TESTS='' TASK_TESTS='' REGRESSION_ARG='' REG_SET='' CHECK=1 TTL=3h READY_TIMEOUT=600 LIVE_ENV=''
  FLAVOR=m1.2medium RECONNECTS=5
  local -a REPO_ARGS=() PYTEST_ARGS=()
  while (($#)); do
    case $1 in
      --task) TASK=$2; shift 2 ;;
      --repo) REPO_ARGS+=("$2"); shift 2 ;;
      --tests) TESTS=$2; shift 2 ;;
      --task-tests) TASK_TESTS=$2; shift 2 ;;
      --regression) REGRESSION_ARG=$2; REG_SET=1; shift 2 ;;
      --no-check) CHECK=0; shift ;;
      --flavor) FLAVOR=$2; shift 2 ;;
      --ttl) TTL=$2; shift 2 ;;
      --ready-timeout) READY_TIMEOUT=$2; shift 2 ;;
      --reconnects) RECONNECTS=$2; shift 2 ;;
      --out) OUT=$2; shift 2 ;;
      --live-env) LIVE_ENV=$2; shift 2 ;;
      --) shift; PYTEST_ARGS=("$@"); break ;;
      *) die "неизвестный аргумент $1" ;;
    esac
  done
  [[ -n $TASK && -n $TESTS && ${#REPO_ARGS[@]} -gt 0 ]] || die "нужны --task, --repo <репо>=<ветка> и --tests <ветка>"
  [[ -z $LIVE_ENV || -r $LIVE_ENV ]] || die "--live-env: файл $LIVE_ENV не читается"
  [[ $TASK =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "имя задачи — строчные буквы, цифры, дефис: $TASK"
  local ttl_min
  ttl_min=$(ttl_minutes "$TTL") || die "--ttl: 3h, 90m или минуты"

  # проект задачи, ветки, рецепт — до облака (код 2 без ВМ)
  declare -gA BRANCH=()
  local -a REPOS=()
  local r repo branch
  for r in "${REPO_ARGS[@]}"; do
    repo=${r%%=*} branch=${r#*=}
    [[ $r == *=* && -n $branch ]] || die "--repo $r: нужно <репо>=<ветка>"
    repo_path "$repo" >/dev/null || die "--repo: неизвестный репозиторий $repo (reports, gw, demo, devops)"
    BRANCH[$repo]=$branch
    REPOS+=("$repo")
  done
  PROJECT=${REPOS[0]}
  [[ -f $(recipe_file "$PROJECT") ]] || die "нет рецепта стенда для $PROJECT (stand/a2/recipes/$PROJECT.sh)"
  local CHECK_SKIP=''
  [[ $CHECK == 1 ]] && ! recipe_has check && { CHECK=0; CHECK_SKIP=1; }
  for repo in devops demo; do
    [[ -n ${BRANCH[$repo]:-} ]] || { BRANCH[$repo]=main; REPOS+=("$repo"); }
  done
  [[ -n $TASK_TESTS ]] || TASK_TESTS=tests/$PROJECT/$TASK
  local -a REGRESSION=()
  if [[ -n $REG_SET ]]; then
    IFS=, read -r -a REGRESSION <<<"$REGRESSION_ARG"
  else
    REGRESSION=("$PROJECT")
  fi
  for repo in "${REPOS[@]}"; do
    for branch in "${BRANCH[$repo]}" main; do
      git -C "$(repo_path "$repo")" rev-parse -q --verify "refs/heads/$branch" >/dev/null ||
        die "$repo: нет локальной ветки $branch ($(repo_path "$repo"))"
    done
  done
  for branch in "$TESTS" main; do
    git -C "$E2E_REPO" rev-parse -q --verify "refs/heads/$branch" >/dev/null || die "e2e: нет локальной ветки $branch"
  done

  # ключ API — до облака (A10): вывод называет переменную, не значение
  A2 key || exit 2

  local stamp
  stamp=$(date -u +%Y%m%d-%H%M%S)
  OUT=${OUT:-$E2E_TREE/runs/$TASK/$stamp}
  mkdir -p "$OUT" || die "не создать каталог итогов $OUT"
  OUT=$(cd "$OUT" && pwd)
  : >"$OUT/stand.log"
  STATE=$(mktemp -d "${TMPDIR:-/tmp}/e2e-stand.XXXXXX")
  chmod 700 "$STATE"
  VM_NAME="e2e-$TASK-$stamp"
  echo "$VM_NAME" >"$STATE/name"
  ssh_init

  trap on_exit EXIT
  trap 'on_signal 130' INT
  trap 'on_signal 143' TERM
  trap 'on_signal 129' HUP

  sl "прогон $TASK: проект $PROJECT, тесты $TESTS ($TASK_TESTS), регрессия ${REGRESSION[*]:-нет}, проверки $([[ $CHECK == 1 ]] && echo да || echo нет)"
  sl "ВМ $VM_NAME: тариф $FLAVOR, срок жизни $ttl_min мин; итоги — $OUT"

  # SHA доставляемых веток (R7)
  : >"$OUT/shas"
  for repo in "${REPOS[@]}"; do
    printf '%s %s %s\n' "$repo" "${BRANCH[$repo]}" "$(git -C "$(repo_path "$repo")" rev-parse "refs/heads/${BRANCH[$repo]}")" >>"$OUT/shas"
  done
  for branch in $(printf '%s\n' "$TESTS" main | sort -u); do
    printf 'e2e %s %s\n' "$branch" "$(git -C "$E2E_REPO" rev-parse "refs/heads/$branch")" >>"$OUT/shas"
  done

  # рубеж 2: уборщик просроченных ВМ проекта
  A2 reap 2>&1 | sed 's/^/  /' >&2

  # --- vm
  step vm start
  if ! A2 create "$STATE" "$VM_NAME" "$ttl_min" "$FLAVOR" 2>&1 | sed 's/^/  /' >&2; then
    step vm end 2
    [[ -s $STATE/id ]] || sl "если ВМ всё же создана без имени — \`stand.sh reap\` через 10 мин"
    return 2
  fi
  local age
  age=$(A2 age "$STATE") || { step vm end 2; return 2; }
  DEADLINE=$(($(date +%s) - age + ttl_min * 60))
  step vm end 0

  # --- ready (R3): active + адрес → ssh → таймер выключения → cloud-init → замок dpkg
  step ready start
  local t0 rc
  t0=$(date +%s)
  rem() { echo $((READY_TIMEOUT - ($(date +%s) - t0))); }
  if ! A2 wait "$STATE" "$READY_TIMEOUT" 2>&1 | sed 's/^/  /' >&2; then
    step ready end 2
    return 2
  fi
  IP=$(<"$STATE/ip")
  [[ -n $LIVE_ENV ]] && live_env_lines | sed -n -E 's/^[A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|URL)=//p' |
    awk 'length >= 3' >>"$STATE/mask"
  build_mask
  until timeout --foreground 15 ssh "${SSH_OPTS[@]}" "e2e@$IP" true >/dev/null 2>&1; do
    if (($(rem) <= 0)); then
      sl "ssh к ВМ не открылся за $READY_TIMEOUT с"
      step ready end 2
      return 2
    fi
    sleep 5
  done
  # рубеж 3: таймер выключения на остаток срока, в минутах вниз
  local mins=$(($(left) / 60))
  if ! vm "sudo shutdown -P +$mins >/dev/null 2>&1; test -f /run/systemd/shutdown/scheduled" >/dev/null 2>&1; then
    sl "таймер выключения ВМ не назначен"
    step ready end 2
    return 2
  fi
  sl "таймер выключения ВМ: через $mins мин"
  # cloud-init: код ≠ 0 — ошибка шага; обрыв ssh (255: cloud-init перезапускает sshd) — повтор
  while :; do
    (($(rem) > 0)) || { sl "cloud-init не завершился за $READY_TIMEOUT с"; step ready end 2; return 2; }
    timeout --foreground "$(rem)" ssh "${SSH_OPTS[@]}" "e2e@$IP" 'cloud-init status --wait >/dev/null'
    rc=$?
    ((rc == 255)) || break
    sleep 5
  done
  if ((rc != 0)); then
    sl "cloud-init: код $rc; состояние и хвост cloud-init.log:"
    timeout --foreground 30 ssh "${SSH_OPTS[@]}" "e2e@$IP" \
      'cloud-init status --long; sudo grep -E "WARNING|ERROR" /var/log/cloud-init.log | tail -n 15' 2>&1 | mask | sed 's/^/  | /' >&2
    step ready end 2
    return 2
  fi
  if (($(rem) <= 0)) || ! timeout --foreground "$(rem)" ssh "${SSH_OPTS[@]}" "e2e@$IP" \
    'while sudo fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock >/dev/null 2>&1; do sleep 3; done'; then
    sl "замок dpkg не освободился за $READY_TIMEOUT с"
    step ready end 2
    return 2
  fi
  step ready end 0

  # --- code (R7): полные бандлы одним потоком по ssh
  step code start
  vm 'mkdir -p run/bundles run/stand run/out run/tmp' || { step code end 2; return 2; }
  tar czf - -C "$HERE" a2.py recipes remote | vm 'tar xzf - -C run/stand' || { step code end 2; return 2; }
  local -a refs
  for repo in "${REPOS[@]}"; do
    refs=("refs/heads/${BRANCH[$repo]}")
    [[ ${BRANCH[$repo]} == main ]] || refs+=(refs/heads/main)
    git -C "$(repo_path "$repo")" bundle create - "${refs[@]}" 2>/dev/null | vm "cat > run/bundles/$repo.bundle" ||
      { sl "бандл $repo не доставлен"; step code end 2; return 2; }
  done
  refs=(refs/heads/main)
  [[ $TESTS == main ]] || refs+=("refs/heads/$TESTS")
  git -C "$E2E_REPO" bundle create - "${refs[@]}" 2>/dev/null | vm 'cat > run/bundles/e2e.bundle' ||
    { sl "бандл e2e не доставлен"; step code end 2; return 2; }
  local task_tree=e2e-main
  [[ $TESTS == main ]] || task_tree=e2e
  {
    declare -p BRANCH
    local -a ALL=("${REPOS[@]}" e2e)
    printf 'REPOS=(%s)\n' "${ALL[*]}"
    printf 'PROJECT=%q\nTESTS_BRANCH=%q\nTASK_TREE=%q\nTASK_TESTS=%q\nCHECK=%q\nFLAVOR=%q\n' \
      "$PROJECT" "$TESTS" "$task_tree" "$TASK_TESTS" "$CHECK" "$FLAVOR"
    declare -p REGRESSION PYTEST_ARGS | sed 's/^declare -a/declare -ga/'
  } | vm 'cat > run/env' || { step code end 2; return 2; }
  if [[ -n $LIVE_ENV ]]; then
    live_env_lines | vm 'umask 077; cat > run/live.env' || { sl "live.env не доставлен"; step code end 2; return 2; }
    sl "== $(ts) live: платные тесты включены (E2E_LIVE=1), переменных $(live_env_lines | wc -l)"
  fi
  remote_step code bash run/stand/remote/remote.sh code
  rc=$?
  step code end "$rc"
  ((rc == 0)) || return 2

  # --- prepare (R8): общая часть и рецепт проекта
  step prepare start
  remote_step prepare bash run/stand/remote/remote.sh prepare
  rc=$?
  if ((rc == 0)) && recipe_has prepare; then
    remote_step prepare bash run/stand/remote/remote.sh recipe prepare
    rc=$?
  fi
  step prepare end "$rc"
  ((rc == 0)) || return 2

  # --- build, pull (R9): образы — до тестов, последовательно
  step build start
  rc=0
  if recipe_has build; then
    remote_step build bash run/stand/remote/remote.sh recipe build
    rc=$?
  else
    sl "== $(ts) build skip"
  fi
  ((rc == 0)) && { remote_step build bash run/stand/remote/remote.sh fakehost; rc=$?; }
  step build end "$rc"
  ((rc == 0)) || return 2
  step pull start
  remote_step pull bash run/stand/remote/remote.sh pull
  rc=$?
  step pull end "$rc"
  ((rc == 0)) || return 2

  # --- task, regression, check (R10): одновременно, юнитом systemd (обрыв ssh не губит прогон)
  if (($(left) < 600)); then
    sl "до конца срока жизни ВМ меньше 10 мин — тесты не начаты"
    return 2
  fi
  [[ -n $CHECK_SKIP ]] && sl "== $(ts) check skip"
  vm 'sudo systemd-run --unit=e2e-sets --quiet --collect --uid="$(id -u)" --gid="$(id -g)" \
        -p WorkingDirectory="$HOME/run" --setenv=HOME="$HOME" --setenv=USER="$USER" --setenv=PATH="$PATH" \
        bash "$HOME/run/stand/remote/remote.sh" sets' || { sl "наборы тестов не запущены"; return 2; }
  SETS_STARTED=1
  stream_sets
  rc=$?
  ((rc == 0)) || return 2
  sl "наборы завершены"

  # итог по кодам наборов
  timeout --foreground 60 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'cat run/out/codes' >"$STATE/codes" 2>/dev/null || { sl "коды наборов не получены"; return 2; }
  local expect=1 got
  ((${#REGRESSION[@]})) && expect=$((expect + 1))
  [[ $CHECK == 1 ]] && expect=$((expect + 1))
  got=$(grep -c '=' "$STATE/codes")
  ((got == expect)) || { sl "кодов наборов $got из $expect"; return 2; }
  sed 's/^/  /' "$STATE/codes" >&2
  if grep -qv '=0$' "$STATE/codes"; then RESULT=1; else RESULT=0; fi
  return 0
}

main() {
  local cmd=${1:-}
  shift || true
  case $cmd in
    run)
      cmd_run "$@"
      local rc=$?
      # run возвращает 2 на ошибке стенда; RESULT — итог тестов, когда наборы прошли до конца
      ((rc == 0)) || RESULT=2
      exit "$RESULT" # EXIT-ловушка: итоги, удаление ВМ, код
      ;;
    infra | reap | status) A2 "$cmd" ;;
    *) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
  esac
}

main "$@"
