#!/usr/bin/env bash
# Стенд прогонов этапа 5 на временной ВМ A2. Полный прогон (`run`): создать ВМ, доставить ветки, собрать, прогнать тесты
# задачи, регрессию и проверки одновременно, привезти итоги, удалить ВМ. Сессия отладки (`up`/`test`/`down`): одна ВМ
# на отладку задачи, круг везёт только новые коммиты. Спеки — корневые tasks/e2e-stand-a2/spec.md, tasks/stand-speed/spec.md;
# README.md рядом.
#
#   stand.sh run  --task <задача> --repo <репо>=<ветка> [--repo …] --tests <ветка neral-e2e>
#                 [--task-tests <путь>] [--regression <проект>,…|''] [--no-check] [--workers <n>] [--flavor m1.medium]
#                 [--ttl 3h] [--idle 30m] [--ready-timeout 600] [--reconnects 5] [--out <каталог>] [--live-env <файл>]
#                 [-- <аргументы pytest>]
#   stand.sh up   --task <задача> --repo <репо>=<ветка> [--repo …] --tests <ветка> [--flavor m1.medium] [--ttl 8h]
#                 [--idle 60m] [--ready-timeout 600] [--out <каталог>]
#   stand.sh test --task <задача> [--repo <репо>=<ветка> …] [--tests <ветка>] [--task-tests <путь>]
#                 [--regression <проект>,…] [--check] [--workers <n>] [--reconnects 5] [--out <каталог>]
#                 [--live-env <файл>] [-- <аргументы>]
#   stand.sh down --task <задача>
#   stand.sh collect --task <задача> [--vm <имя>] [--out <каталог>]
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

# режим монорепо: e2e — подкаталог одного git-репозитория с проектами (reports/, devops/, …), а не сосед;
# тогда ROOT — корень монорепо, проект — $ROOT/<проект>, на ВМ — один клон и рабочие деревья по веткам
MONO_REPO=${MONO_REPO:-} E2E_SUBTREE=''
detect_mono() {
  [[ -n $MONO_REPO ]] && return 0
  local top
  top=$(git -C "$E2E_TREE" rev-parse --show-toplevel 2>/dev/null) || return 1
  [[ $top == "$E2E_TREE" ]] && return 1
  [[ -d $top/e2e && -d $top/reports ]] || return 1
  MONO_REPO=$top
  ROOT=$top
  E2E_SUBTREE=${E2E_TREE#"$ROOT"/}
}
if detect_mono; then
  export REPORTS_REPO=${REPORTS_REPO:-$ROOT/reports} GW_REPO=${GW_REPO:-$ROOT/gw}
  export DEVOPS_REPO=${DEVOPS_REPO:-$ROOT/devops} DEMO_REPO=${DEMO_REPO:-$ROOT/demo}
fi

A2() { python3 -I "$HERE/a2.py" "$@"; }
ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
say() { printf '%s\n' "$*" >&2; }
die() { say "stand: $*"; [[ -n $OUT ]] && printf 'stand: %s\n' "$*" >>"$OUT/stand.log"; exit 2; }

repo_path() {
  if [[ -n $MONO_REPO ]]; then
    # проект — подкаталог монорепо с рецептом; e2e — его дерево тестов; probe — внешний репозиторий как раньше
    case $1 in
      e2e) echo "$E2E_REPO" ;;
      probe) [[ -n ${PROBE_REPO:-} ]] && echo "$PROBE_REPO" ;;
      *) [[ -d $ROOT/$1 ]] && echo "$ROOT/$1" ;;
    esac
    return
  fi
  case $1 in
    reports) echo "$REPORTS_REPO" ;;
    gw) echo "$GW_REPO" ;;
    devops) echo "$DEVOPS_REPO" ;;
    demo) echo "$DEMO_REPO" ;;
    e2e) echo "$E2E_REPO" ;;
    probe) [[ -n ${PROBE_REPO:-} ]] && echo "$PROBE_REPO" ;; # пробный проект стенда (R18)
    *) return 1 ;;
  esac
}
# git-репозиторий, откуда брать ветки проекта (в монорепо — один на все проекты)
repo_git() { if [[ -n $MONO_REPO && $1 != probe ]]; then echo "$MONO_REPO"; else echo "$(repo_path "$1")"; fi; }

ttl_minutes() {
  case $1 in
    *h) echo $((${1%h} * 60)) ;;
    *m) echo "${1%m}" ;;
    *[!0-9]* | '') return 1 ;;
    *) echo "$1" ;;
  esac
}

# ---------- итоги и журнал шагов
OUT='' STATE='' VM_NAME='' IP='' MASK_SED='' MODE='' TASK='' SESSION_DIR='' KNOWN_HOSTS=''
DEADLINE=0 IDLE_MIN=0 TTL_MIN=0

# журнал стенда: строка — в stand.log и в терминал
sl() {
  local line
  line=$(mask <<<"$*")
  printf '%s\n' "$line" >&2
  [[ -n $OUT ]] && printf '%s\n' "$line" >>"$OUT/stand.log"
}
step() { sl "== $(ts) $1 $2${3:+ $3}"; }

# данные окружения ВМ (адреса, id облака) не выходят в вывод и итоги (A7); границы слов — чтобы id не задел SHA
mask() {
  if [[ -n $MASK_SED ]]; then sed -u "$MASK_SED"; else cat; fi
}
build_mask() {
  local v s=''
  while IFS= read -r v; do
    v=$(printf '%s' "$v" | sed 's/[.[\*^$/]/\\&/g')
    s+="s/\\b$v\\b/[vm]/g;" # без угловых скобок: маска попадает и в task.xml
  done < <(cat "$STATE/mask" 2>/dev/null; live_secrets)
  MASK_SED=$s
}

# платный прогон (--live-env): из файла берутся только LLM_* и E2E_LIVE_*, на ВМ — с правами 600; ключи и адреса
# (*KEY, *TOKEN, *SECRET, *PASSWORD, *URL) — в маску вывода
live_env_lines() {
  sed -n -E "s/^(export +)?((LLM|E2E_LIVE)_[A-Z0-9_]*)=([\"']?)(.*)\\4[[:space:]]*\$/\\2=\\5/p" "$LIVE_ENV"
}
live_secrets() {
  [[ -n $LIVE_ENV ]] || return 0
  live_env_lines | sed -n -E 's/^[A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|URL)=//p' | awk 'length >= 3'
}
# файл на ВМ — при каждой доставке кода: без --live-env круг идёт без платных тестов
ship_live() {
  if [[ -z $LIVE_ENV ]]; then
    vm 'rm -f run/live.env'
    return
  fi
  live_env_lines | vm 'umask 077; cat > run/live.env' || { sl "live.env не доставлен"; return 2; }
  sl "== $(ts) live: платные тесты включены (E2E_LIVE=1), переменных $(live_env_lines | wc -l)"
}

# ---------- ssh к ВМ: свой known_hosts (прогона или сессии), accept-new, имена хешированы (R4 стенда, R2)
SSH_OPTS=()
ssh_init() {
  local keys key
  keys=$(sed -n 's/^KEYS_DIR=//p' "$(inventory_file)")
  key=$(sed -n 's/^VM_KEY_FILE=//p' "$(inventory_file)")
  SSH_OPTS=(-i "$keys/$key" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 -o ConnectionAttempts=6
    -o UserKnownHostsFile="$KNOWN_HOSTS" -o GlobalKnownHostsFile="$KNOWN_HOSTS" -o HashKnownHosts=yes
    -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o LogLevel=ERROR)
}
inventory_file() { echo "${A2_TEST_INVENTORY:-$DEVOPS_REPO/servers/a2-test/inventory.env}"; }
vm() { ssh "${SSH_OPTS[@]}" "e2e@$IP" "$@"; }

# секунд до конца срока жизни ВМ (R5): срок — жёсткий предел прогона
left() { echo $((DEADLINE - $(date +%s))); }

# шаг на ВМ: вывод — в терминал и итоги steps/<шаг>.log, предел — срок жизни минус 2 мин. На ВМ шаг идёт под замком
# и пишет вывод ещё и в свой лог (`remote.sh logged`): обрыв ssh его не прерывает, повтор (R19) ждёт его конца
remote_step() {
  local name=$1
  shift
  local lim=$(($(left) - 120))
  ((lim > 0)) || { sl "срок жизни ВМ истекает — шаг $name не начат"; return 2; }
  mkdir -p "$OUT/steps"
  timeout --foreground "$lim" ssh "${SSH_OPTS[@]}" "e2e@$IP" bash run/stand/remote/remote.sh logged "$name" "$@" 2>&1 |
    mask | tee -a "$OUT/steps/$name.log" | sed -u "s/^/  [$name] /" >&2
  local rc=${PIPESTATUS[0]}
  if ((rc != 0)); then
    sl "шаг $name: код $rc; хвост лога:"
    tail -n 20 "$OUT/steps/$name.log" | sed 's/^/  | /' >&2
  fi
  return "$rc"
}

# повтор шага подготовки при обрыве ssh (код 255), до 3 раз с паузой 10 с (R19)
retrying() {
  local name=$1 n=0 rc
  shift
  while :; do
    "$@"
    rc=$?
    ((rc == 255 && n < 3)) || return "$rc"
    n=$((n + 1))
    sl "== $(ts) retry $name $n"
    sleep 10
  done
}

recipe_file() { echo "$HERE/recipes/$1.sh"; }
recipe_has() { [[ -f $(recipe_file "$1") ]] && bash -c '. "$1"; declare -F "$2" >/dev/null' _ "$(recipe_file "$1")" "$2"; }
# каталог регрессии проекта (R17): REG_DIR рецепта, по умолчанию tests/<репо>
reg_dir() {
  local d=''
  [[ -f $(recipe_file "$1") ]] && d=$(bash -c '. "$1"; echo "${REG_DIR:-}"' _ "$(recipe_file "$1")")
  echo "${d:-tests/$1}"
}

# ---------- пульс ВМ (R7, R9): beat в комментарии; у сессии — ещё таймер выключения на min(idle, остаток срока)
PULSE_PID=''
timer_min() {
  local t=$(($(left) / 60))
  ((IDLE_MIN > 0 && IDLE_MIN < t)) && t=$IDLE_MIN
  ((t < 1)) && t=1
  echo "$t"
}
pulse_once() {
  [[ -s $STATE/id ]] || return 0
  A2 beat "$STATE" ${LOST:+lost} >/dev/null 2>&1
  if [[ $MODE != run && -s $STATE/ip ]]; then
    timeout --foreground 30 ssh "${SSH_OPTS[@]}" "e2e@$(<"$STATE/ip")" "sudo shutdown -P +$(timer_min) >/dev/null 2>&1" \
      >/dev/null 2>&1
  fi
}
pulse_start() {
  local every=$((IDLE_MIN * 30))
  ((every > 0 && every <= 300)) || every=300
  # замок круга (R10) — не наследуется: осиротевший sleep пульса не должен держать его
  (
    [[ -n $SESSION_LOCK ]] && exec {SESSION_LOCK}>&-
    while sleep "$every"; do pulse_once; done
  ) >/dev/null 2>&1 &
  PULSE_PID=$!
}
pulse_stop() {
  [[ -n $PULSE_PID ]] && kill "$PULSE_PID" 2>/dev/null
  PULSE_PID=''
}

SESSION_LOCK=''

# ---------- удаление и итоги: рубеж 1 (R5 стенда)
RESULT=2 SIG_CODE='' CLEANED='' SETS_STARTED='' DEL_FAILED='' LOST='' DELETE_AFTER=''

# итоги с ВМ: остановить наборы (если прерван), сведения о ВМ, архив run/out
collect_out() {
  step collect start
  [[ -n $SETS_STARTED ]] && timeout --foreground 60 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'sudo systemctl stop e2e-sets 2>/dev/null; true' >/dev/null 2>&1
  timeout --foreground 120 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'bash run/stand/remote/remote.sh info' >/dev/null 2>&1
  local rc
  timeout --foreground 300 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'tar czf - -C run/out .' 2>/dev/null | tar xzf - -C "$OUT" 2>/dev/null
  rc=${PIPESTATUS[0]}
  step collect end "$rc"
  return "$rc"
}

delete_vm() {
  step delete start
  if A2 delete "$STATE" 2>&1 | mask | sed 's/^/  /' >&2; then
    step delete end 0
  else
    step delete end 3
    DEL_FAILED=1
    sl "ВМ $VM_NAME не удалена — \`stand.sh reap\` или владелец"
  fi
}

cleanup() {
  [[ -n $CLEANED ]] && return
  CLEANED=1
  trap '' INT TERM HUP
  pulse_stop
  if [[ -n $STATE && -s $STATE/id ]]; then
    case $MODE in
      run | up)
        if [[ -n $LOST ]]; then
          # R20: наборы на ВМ доходят до конца; ВМ (lost=1) ждёт collect, уборщик удалит её по сроку
          A2 beat "$STATE" lost >/dev/null 2>&1
          sl "связь с ВМ потеряна: ВМ $VM_NAME оставлена, наборы на ней идут до конца; итоги — \`stand.sh collect --task $TASK\`"
        elif [[ $MODE == up && $RESULT == 0 && -z $SIG_CODE ]]; then
          pulse_once
          sl "сессия готова: ВМ $VM_NAME; круг — \`stand.sh test --task $TASK\`, конец — \`stand.sh down --task $TASK\`"
        else
          [[ $MODE == run && -n $IP ]] && collect_out
          delete_vm
          [[ $MODE == up && -z $DEL_FAILED ]] && rm -f "$SESSION_DIR/known_hosts"
        fi
        ;;
      test)
        if [[ -n $LOST ]]; then
          sl "связь с ВМ сессии потеряна: итоги круга — \`stand.sh collect --task $TASK\`"
        elif [[ -n $SETS_STARTED && -n $IP ]]; then
          collect_out
        fi
        pulse_once
        ;;
      collect)
        if [[ -n $DELETE_AFTER ]]; then delete_vm; else pulse_once; fi
        ;;
    esac
  fi
  finish_out
  [[ -n $STATE ]] && rm -rf "$STATE"
}

# итоги прогона: убрать данные окружения из привезённых файлов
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
  case $MODE in
    run | up) sl "прерывание (сигнал, код $1): сбор итогов и удаление ВМ" ;;
    *) sl "прерывание (сигнал, код $1): наборы остановлены, итоги привозятся, ВМ остаётся" ;;
  esac
  [[ -n $STREAMING ]] && return
  exit "$1"
}
set_traps() {
  trap on_exit EXIT
  trap 'on_signal 130' INT
  trap 'on_signal 143' TERM
  trap 'on_signal 129' HUP
}

new_state() {
  STATE=$(mktemp -d "${TMPDIR:-/tmp}/e2e-stand.XXXXXX")
  chmod 700 "$STATE"
}

new_out() {
  local stamp
  stamp=$(date -u +%Y%m%d-%H%M%S)
  OUT=${OUT:-$E2E_TREE/runs/$TASK/$stamp}
  mkdir -p "$OUT" || { OUT=''; die "не создать каталог итогов"; }
  OUT=$(cd "$OUT" && pwd)
  : >"$OUT/stand.log"
}

# каталог сессии вне git (R2): known_hosts с хешированными именами и замок круга; права 700
session_dir() {
  SESSION_DIR=$E2E_TREE/runs/$TASK/session
  mkdir -p "$SESSION_DIR" && chmod 700 "$SESSION_DIR"
}

check_task() {
  [[ -n $TASK ]] || die "нужно --task <задача>"
  [[ $TASK =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "имя задачи — строчные буквы, цифры, дефис: $TASK"
}

# ---------- поток наборов с переподключением (R6 стенда)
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
      LOST=1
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

# ---------- аргументы run / up / test
TESTS='' TASK_TESTS='' LIVE_ENV='' REGRESSION_ARG='' REG_SET='' CHECK=1 CHECK_SKIP='' WORKERS='' FLAVOR=m1.medium TTL='' IDLE=''
READY_TIMEOUT=600 RECONNECTS=5 VM_ARG=''
declare -a REPO_ARGS=() PYTEST_ARGS=() USER_REPOS=() REPOS=() REG_NAMES=() REG_DIRS=() CHECK_PROJECTS=() PLAN_NOTES=()
declare -A BRANCH=()

parse_args() {
  while (($#)); do
    case $1 in
      --task) TASK=$2; shift 2 ;;
      --repo) REPO_ARGS+=("$2"); shift 2 ;;
      --tests) TESTS=$2; shift 2 ;;
      --task-tests) TASK_TESTS=$2; shift 2 ;;
      --regression) REGRESSION_ARG=$2; REG_SET=1; shift 2 ;;
      --no-check) CHECK=0; shift ;;
      --check) CHECK=1; shift ;;
      --workers) WORKERS=$2; shift 2 ;;
      --flavor) FLAVOR=$2; shift 2 ;;
      --ttl) TTL=$2; shift 2 ;;
      --idle) IDLE=$2; shift 2 ;;
      --ready-timeout) READY_TIMEOUT=$2; shift 2 ;;
      --reconnects) RECONNECTS=$2; shift 2 ;;
      --vm) VM_ARG=$2; shift 2 ;;
      --out) OUT=$2; shift 2 ;;
      --live-env) LIVE_ENV=$2; shift 2 ;;
      --) shift; PYTEST_ARGS=("$@"); break ;;
      *) die "неизвестный аргумент $1" ;;
    esac
  done
  [[ -z $WORKERS || $WORKERS =~ ^[0-9]+$ ]] || die "--workers — число воркеров (0 — без xdist)"
  [[ -z $LIVE_ENV || -r $LIVE_ENV ]] || die "--live-env: файл $LIVE_ENV не читается"
}

# --repo <репо>=<ветка> → BRANCH, USER_REPOS (порядок как в аргументах)
parse_repos() {
  local r repo branch
  for r in "${REPO_ARGS[@]}"; do
    repo=${r%%=*} branch=${r#*=}
    [[ $r == *=* && -n $branch ]] || die "--repo $r: нужно <репо>=<ветка>"
    repo_path "$repo" >/dev/null || die "--repo: неизвестный репозиторий $repo (reports, gw, demo, devops, probe — PROBE_REPO)"
    [[ -n ${BRANCH[$repo]:-} ]] || USER_REPOS+=("$repo")
    BRANCH[$repo]=$branch
  done
}

check_branches() {
  local repo branch
  for repo in "${REPOS[@]}"; do
    for branch in "${BRANCH[$repo]}" main; do
      git -C "$(repo_git "$repo")" rev-parse -q --verify "refs/heads/$branch" >/dev/null ||
        die "$repo: нет локальной ветки $branch ($(repo_git "$repo"))"
    done
  done
  for branch in "$TESTS" main; do
    git -C "$E2E_REPO" rev-parse -q --verify "refs/heads/$branch" >/dev/null || die "e2e: нет локальной ветки $branch"
  done
}

# код ветки проекта отличается от main (без документов задачи) — проект затронут (R17)
touched() {
  if [[ -n $MONO_REPO && $1 != probe ]]; then
    # в монорепо проект — подкаталог; e2e в роли проекта не бывает
    ! git -C "$MONO_REPO" diff --quiet "refs/heads/main...refs/heads/${BRANCH[$1]}" -- "$1/" ":!$1/tasks"
  else
    ! git -C "$(repo_path "$1")" diff --quiet "refs/heads/main...refs/heads/${BRANCH[$1]}" -- . ':!tasks'
  fi
}

# состав регрессии и проверок (R17): явный --regression — как задан; иначе каждый затронутый проект, чей каталог
# регрессии есть в main neral-e2e; проверки — проект задачи и затронутые, у кого рецепт их задаёт
plan_sets() {
  local p dir
  local -a names=()
  REG_NAMES=() REG_DIRS=() CHECK_PROJECTS=() PLAN_NOTES=()
  if [[ -n $REG_SET ]]; then
    IFS=, read -r -a names <<<"$REGRESSION_ARG"
    for p in "${names[@]}"; do
      [[ -n $p ]] || continue
      REG_NAMES+=("$p")
      REG_DIRS+=("$(reg_dir "$p")")
    done
  elif [[ $MODE == run ]]; then
    for p in "${USER_REPOS[@]}"; do
      if ! touched "$p"; then
        PLAN_NOTES+=("regression skip $p: код = main")
        continue
      fi
      dir=$(reg_dir "$p")
      if ! git -C "$E2E_REPO" cat-file -e "refs/heads/main:${E2E_SUBTREE:+$E2E_SUBTREE/}$dir" 2>/dev/null; then
        PLAN_NOTES+=("regression skip $p: нет $dir в main neral-e2e")
        continue
      fi
      REG_NAMES+=("$p")
      REG_DIRS+=("$dir")
    done
    ((${#REG_NAMES[@]})) || PLAN_NOTES+=("== $(ts) regression skip")
  fi
  CHECK_SKIP=''
  if [[ $CHECK == 1 ]]; then
    for p in "${USER_REPOS[@]}"; do
      [[ $p == "$PROJECT" ]] || touched "$p" || continue
      recipe_has "$p" check && CHECK_PROJECTS+=("$p")
    done
    ((${#CHECK_PROJECTS[@]})) || CHECK_SKIP=1
  fi
}

# окружение прогона на ВМ (remote.sh читает run/env)
write_env() {
  local task_tree=e2e-main
  [[ $TESTS == main ]] || task_tree=e2e
  {
    declare -p BRANCH
    local -a ALL=("${REPOS[@]}" e2e)
    printf 'REPOS=(%s)\n' "${ALL[*]}"
    printf 'PROJECT=%q\nTESTS_BRANCH=%q\nTASK_TREE=%q\nTASK_TESTS=%q\nFLAVOR=%q\nWORKERS=%q\nDEADLINE=%q\nMONO_REPO=%q\nE2E_SUBTREE=%q\n' \
      "$PROJECT" "$TESTS" "$task_tree" "$TASK_TESTS" "$FLAVOR" "$WORKERS" "$DEADLINE" "${MONO_REPO:+$MONO_REPO}" "$E2E_SUBTREE"
    declare -p REG_DIRS CHECK_PROJECTS PYTEST_ARGS | sed 's/^declare -a/declare -ga/'
  } | vm 'cat > run/env'
}

# ветки сессии на ВМ (run/session): проект, репозитории, ветка тестов
write_session() {
  {
    echo "project $PROJECT"
    local repo
    for repo in "${REPOS[@]}"; do echo "repo $repo ${BRANCH[$repo]}"; done
    echo "tests $TESTS"
  } | vm 'cat > run/session'
}

# ---------- подготовка ВМ: vm, ready, code, prepare, build, pull (run и up)
do_code_full() {
  vm 'mkdir -p run/bundles run/out run/tmp' || return
  ship_stand || return
  local repo sha
  local -a refs
  if [[ -n $MONO_REPO ]]; then
    # один бандл монорепо: ветки проектов (каждая с main), ветка тестов и main (~10 МБ)
    refs=()
    for repo in "${REPOS[@]}"; do
      [[ $repo == probe ]] && continue
      refs+=("refs/heads/${BRANCH[$repo]}")
    done
    [[ $TESTS == main ]] || refs+=("refs/heads/$TESTS")
    refs+=(refs/heads/main)
    mapfile -t refs < <(printf '%s\n' "${refs[@]}" | awk '!s[$0]++')
    git -C "$MONO_REPO" bundle create - "${refs[@]}" 2>/dev/null | vm 'cat > run/bundles/mono.bundle' ||
      { sl "бандл монорепо не доставлен"; return 2; }
    sl "bundle mono full $(git -C "$MONO_REPO" rev-parse refs/heads/main)"
    if [[ -n ${BRANCH[probe]:-} ]]; then
      refs=("refs/heads/${BRANCH[probe]}")
      [[ ${BRANCH[probe]} == main ]] || refs+=(refs/heads/main)
      git -C "$(repo_path probe)" bundle create - "${refs[@]}" 2>/dev/null | vm 'cat > run/bundles/probe.bundle' ||
        { sl "бандл probe не доставлен"; return 2; }
      sl "bundle probe full $(git -C "$(repo_path probe)" rev-parse "refs/heads/${BRANCH[probe]}")"
    fi
    write_env || return
    ship_live || return
    remote_step code bash run/stand/remote/remote.sh code
    return
  fi
  for repo in "${REPOS[@]}"; do
    refs=("refs/heads/${BRANCH[$repo]}")
    [[ ${BRANCH[$repo]} == main ]] || refs+=(refs/heads/main)
    git -C "$(repo_path "$repo")" bundle create - "${refs[@]}" 2>/dev/null | vm "cat > run/bundles/$repo.bundle" ||
      { sl "бандл $repo не доставлен"; return 2; }
    sha=$(git -C "$(repo_path "$repo")" rev-parse "refs/heads/${BRANCH[$repo]}")
    sl "bundle $repo full $sha"
  done
  refs=(refs/heads/main)
  [[ $TESTS == main ]] || refs+=("refs/heads/$TESTS")
  git -C "$E2E_REPO" bundle create - "${refs[@]}" 2>/dev/null | vm 'cat > run/bundles/e2e.bundle' ||
    { sl "бандл e2e не доставлен"; return 2; }
  write_env || return
  ship_live || return
  remote_step code bash run/stand/remote/remote.sh code
}

# код стенда на ВМ — каждый раз заново (он мал, а меняется вместе со стендом)
ship_stand() {
  tar czf - -C "$HERE" a2.py recipes remote | vm 'rm -rf run/stand && mkdir -p run/stand && tar xzf - -C run/stand'
}

do_prepare() {
  remote_step prepare bash run/stand/remote/remote.sh prepare || return
  if recipe_has "$PROJECT" prepare; then
    remote_step prepare bash run/stand/remote/remote.sh recipe prepare
  fi
}

# сборка (R4): только изменившееся — план даёт ВМ по SHA последней успешной сборки
build_items() {
  local x
  for x in "$@"; do
    remote_step build bash run/stand/remote/remote.sh build-one "$x" || return
  done
}
build_plan() { timeout --foreground 120 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'bash run/stand/remote/remote.sh build-plan' >"$STATE/plan"; }
do_build() {
  local rc
  retrying build build_plan
  rc=$?
  ((rc == 0)) || { step build end "$rc"; return 2; }
  local -a plan
  mapfile -t plan <"$STATE/plan"
  if ((${#plan[@]} == 0)); then
    sl "== $(ts) build skip"
    return 0
  fi
  step build start
  retrying build build_items "${plan[@]}"
  rc=$?
  step build end "$rc"
  ((rc == 0)) || return 2
}

do_pull() {
  local rc
  step pull start
  retrying pull remote_step pull bash run/stand/remote/remote.sh pull
  rc=$?
  step pull end "$rc"
  ((rc == 0)) || return 2
}

provision() {
  local rc
  step vm start
  if ! A2 create "$STATE" "$VM_NAME" "$TTL_MIN" "$FLAVOR" "$IDLE_MIN" 2>&1 | sed 's/^/  /' >&2; then
    step vm end 2
    [[ -s $STATE/id ]] || sl "если ВМ всё же создана без имени — \`stand.sh reap\` через 10 мин"
    return 2
  fi
  local age
  age=$(A2 age "$STATE") || { step vm end 2; return 2; }
  DEADLINE=$(($(date +%s) - age + TTL_MIN * 60))
  step vm end 0
  pulse_start

  # --- ready (R3 стенда): active + адрес → ssh → таймер выключения → cloud-init → замок dpkg
  step ready start
  local t0
  t0=$(date +%s)
  rem() { echo $((READY_TIMEOUT - ($(date +%s) - t0))); }
  if ! A2 wait "$STATE" "$READY_TIMEOUT" 2>&1 | sed 's/^/  /' >&2; then
    step ready end 2
    return 2
  fi
  IP=$(<"$STATE/ip")
  build_mask
  until timeout --foreground 15 ssh "${SSH_OPTS[@]}" "e2e@$IP" true >/dev/null 2>&1; do
    if (($(rem) <= 0)); then
      sl "ssh к ВМ не открылся за $READY_TIMEOUT с"
      step ready end 2
      return 2
    fi
    sleep 5
  done
  # рубеж 3: таймер выключения — у run на остаток срока, у сессии — на простой (R7)
  local mins=$(($(left) / 60))
  [[ $MODE == up ]] && mins=$(timer_min)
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

  # --- code (R7 стенда): полные бандлы одним потоком по ssh
  step code start
  retrying code do_code_full
  rc=$?
  step code end "$rc"
  ((rc == 0)) || return 2

  # --- prepare (R8 стенда): общая часть и рецепт проекта
  step prepare start
  retrying prepare do_prepare
  rc=$?
  step prepare end "$rc"
  ((rc == 0)) || return 2

  # --- build, pull (R9 стенда, R4): образы — до тестов, последовательно
  do_build || return 2
  do_pull || return 2
}

# ---------- наборы: task, regression, check (R10 стенда) — одновременно, юнитом systemd (обрыв ssh не губит прогон)
run_sets() {
  if (($(left) < 600)); then
    sl "до конца срока жизни ВМ меньше 10 мин — тесты не начаты"
    return 2
  fi
  [[ -n $CHECK_SKIP ]] && sl "== $(ts) check skip"
  vm 'sudo systemd-run --unit=e2e-sets --quiet --collect --uid="$(id -u)" --gid="$(id -g)" \
        -p WorkingDirectory="$HOME/run" --setenv=HOME="$HOME" --setenv=USER="$USER" --setenv=PATH="$PATH" \
        bash "$HOME/run/stand/remote/remote.sh" sets' || { sl "наборы тестов не запущены"; return 2; }
  SETS_STARTED=1
  stream_sets || return 2
  sl "наборы завершены"
  codes_result
}

# итог по кодам наборов: все наборы отчитались и все зелёные — 0, иначе 1; нет кодов — 2
codes_result() {
  timeout --foreground 60 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'cat run/out/codes; echo "planned=$(cat run/out/planned 2>/dev/null)"' \
    >"$STATE/codes" 2>/dev/null || { sl "коды наборов не получены"; return 2; }
  local expect got
  expect=$(sed -n 's/^planned=//p' "$STATE/codes")
  sed -i '/^planned=/d' "$STATE/codes"
  got=$(grep -c '=' "$STATE/codes")
  [[ -n $expect ]] && ((got == expect)) || { sl "кодов наборов $got из ${expect:-?}"; return 2; }
  sed 's/^/  /' "$STATE/codes" >&2
  if grep -qv '=0$' "$STATE/codes"; then RESULT=1; else RESULT=0; fi
  return 0
}

# ---------- run: полный прогон на свежей ВМ
cmd_run() {
  MODE=run
  parse_args "$@"
  TTL=${TTL:-3h} IDLE=${IDLE:-30m}
  check_task
  [[ -n $TESTS && ${#REPO_ARGS[@]} -gt 0 ]] || die "нужны --task, --repo <репо>=<ветка> и --tests <ветка>"
  TTL_MIN=$(ttl_minutes "$TTL") || die "--ttl: 3h, 90m или минуты"
  IDLE_MIN=$(ttl_minutes "$IDLE") || die "--idle: 30m, 1h или минуты"

  # проект задачи, ветки, рецепт, состав наборов — до облака (код 2 без ВМ)
  parse_repos
  PROJECT=${USER_REPOS[0]}
  [[ -f $(recipe_file "$PROJECT") ]] || die "нет рецепта стенда для $PROJECT (stand/a2/recipes/$PROJECT.sh)"
  REPOS=("${USER_REPOS[@]}")
  local repo
  for repo in devops demo; do
    [[ -n ${BRANCH[$repo]:-} ]] || { BRANCH[$repo]=main; REPOS+=("$repo"); }
  done
  [[ -n $TASK_TESTS ]] || TASK_TESTS=tests/$PROJECT/$TASK
  check_branches
  plan_sets

  # ключ API — до облака (A10 стенда): вывод называет переменную, не значение
  A2 key || exit 2

  new_out
  new_state
  KNOWN_HOSTS=$STATE/known_hosts
  ssh_init
  # имя ВМ run — с суффиксом; совпадение с живой ВМ — новый суффикс (R20)
  local stamp i
  stamp=$(date -u +%Y%m%d-%H%M%S)
  for i in 1 2 3 4 5; do
    VM_NAME="e2e-$TASK-$stamp-$(od -An -N2 -tx1 /dev/urandom | tr -d ' \n')"
    A2 exists "$VM_NAME" || break
  done
  echo "$VM_NAME" >"$STATE/name"

  set_traps

  sl "прогон $TASK: проект $PROJECT, тесты $TESTS ($TASK_TESTS), регрессия ${REG_NAMES[*]:-нет}, проверки $([[ $CHECK == 1 && -z $CHECK_SKIP ]] && echo "${CHECK_PROJECTS[*]}" || echo нет)"
  local note
  for note in "${PLAN_NOTES[@]}"; do sl "$note"; done
  sl "ВМ $VM_NAME: тариф $FLAVOR, срок жизни $TTL_MIN мин, простой $IDLE_MIN мин; итоги — $OUT"

  # SHA доставляемых веток (R7 стенда)
  : >"$OUT/shas"
  for repo in "${REPOS[@]}"; do
    printf '%s %s %s\n' "$repo" "${BRANCH[$repo]}" "$(git -C "$(repo_git "$repo")" rev-parse "refs/heads/${BRANCH[$repo]}")" >>"$OUT/shas"
  done
  local branch
  for branch in $(printf '%s\n' "$TESTS" main | sort -u); do
    printf 'e2e %s %s\n' "$branch" "$(git -C "$E2E_REPO" rev-parse "refs/heads/$branch")" >>"$OUT/shas"
  done

  # рубеж 2: уборщик просроченных ВМ проекта
  A2 reap 2>&1 | sed 's/^/  /' >&2

  provision || return 2
  run_sets
}

# ---------- up: ВМ сессии отладки — подготовить и оставить (R1)
cmd_up() {
  MODE=up
  parse_args "$@"
  TTL=${TTL:-8h} IDLE=${IDLE:-60m}
  check_task
  [[ -n $TESTS && ${#REPO_ARGS[@]} -gt 0 ]] || die "нужны --task, --repo <репо>=<ветка> и --tests <ветка>"
  TTL_MIN=$(ttl_minutes "$TTL") || die "--ttl: 8h, 90m или минуты"
  IDLE_MIN=$(ttl_minutes "$IDLE") || die "--idle: 60m, 1h или минуты"
  parse_repos
  PROJECT=${USER_REPOS[0]}
  [[ -f $(recipe_file "$PROJECT") ]] || die "нет рецепта стенда для $PROJECT (stand/a2/recipes/$PROJECT.sh)"
  REPOS=("${USER_REPOS[@]}")
  local repo
  for repo in devops demo; do
    [[ -n ${BRANCH[$repo]:-} ]] || { BRANCH[$repo]=main; REPOS+=("$repo"); }
  done
  [[ -n $TASK_TESTS ]] || TASK_TESTS=tests/$PROJECT/$TASK
  check_branches
  A2 key || exit 2

  new_state
  trap '[[ -n $STATE ]] && rm -rf "$STATE"' EXIT
  A2 reap 2>&1 | sed 's/^/  /' >&2
  A2 find "$STATE" "$TASK" session >/dev/null
  case $? in
    0) rm -f "$STATE/id"; die "сессия есть: \`stand.sh test --task $TASK\` или \`stand.sh down --task $TASK\`" ;;
    4) ;;
    *) die "ВМ сессии не найти: ошибка API" ;;
  esac

  session_dir
  rm -f "$SESSION_DIR/known_hosts"
  KNOWN_HOSTS=$SESSION_DIR/known_hosts
  ssh_init
  new_out
  VM_NAME="e2e-$TASK-s-$(date -u +%Y%m%d-%H%M%S)"
  echo "$VM_NAME" >"$STATE/name"
  set_traps

  sl "сессия $TASK: проект $PROJECT, тесты $TESTS"
  sl "ВМ $VM_NAME: тариф $FLAVOR, срок жизни $TTL_MIN мин, простой $IDLE_MIN мин; итоги — $OUT"
  : >"$OUT/shas"
  for repo in "${REPOS[@]}"; do
    printf '%s %s %s\n' "$repo" "${BRANCH[$repo]}" "$(git -C "$(repo_git "$repo")" rev-parse "refs/heads/${BRANCH[$repo]}")" >>"$OUT/shas"
  done

  provision || return 2
  # базовый слепок ресурсов Docker (R5) и ветки сессии
  timeout --foreground 120 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'bash run/stand/remote/remote.sh base' 2>&1 | mask | sed 's/^/  /' >&2
  ((PIPESTATUS[0] == 0)) || { sl "базовый слепок не снят"; return 2; }
  write_session || { sl "ветки сессии не записаны"; return 2; }
  RESULT=0
}

# ---------- test: круг сессии — новые коммиты, сборка изменившегося, чистка, наборы (R3–R6, R10)
cmd_test() {
  MODE=test
  CHECK=0 # проверки круга — только по --check (R6)
  parse_args "$@"
  check_task
  session_dir
  exec {SESSION_LOCK}>"$SESSION_DIR/lock"
  flock -n "$SESSION_LOCK" || die "круг идёт: другой \`stand.sh test\` этой сессии ещё работает"
  A2 key || exit 2

  new_state
  set_traps
  A2 find "$STATE" "$TASK" session >/dev/null
  case $? in
    0) ;;
    4) die "сессии нет — \`stand.sh up --task $TASK …\`" ;;
    *) die "ВМ сессии не найти: ошибка API" ;;
  esac
  VM_NAME=$(<"$STATE/name")
  local life
  life=$(A2 life "$STATE") || die "срок ВМ сессии не прочитан"
  read -r age TTL_MIN IDLE_MIN <<<"$life"
  DEADLINE=$(($(date +%s) - age + TTL_MIN * 60))
  KNOWN_HOSTS=$SESSION_DIR/known_hosts
  ssh_init
  vm_online || die "ВМ сессии $VM_NAME недоступна — \`stand.sh down --task $TASK\` и \`up\`"
  # замок на ВМ: наборы прошлого круга ещё идут (R10)
  vm 'systemctl is-active --quiet e2e-sets' && die "круг идёт: наборы на ВМ сессии ещё работают"
  (($(left) >= 600)) || die "до конца срока сессии меньше 10 мин — \`stand.sh down\` и \`up\`"
  pulse_once
  pulse_start

  # ветки сессии; --repo/--tests круга — смена ветки
  local kind a b c age
  declare -A OVR=()
  local r
  for r in "${REPO_ARGS[@]}"; do
    [[ $r == *=* && -n ${r#*=} ]] || die "--repo $r: нужно <репо>=<ветка>"
    OVR[${r%%=*}]=${r#*=}
  done
  local tests_arg=$TESTS
  while read -r kind a b c; do
    case $kind in
      project) PROJECT=$a ;;
      repo) REPOS+=("$a"); BRANCH[$a]=$b ;;
      tests) TESTS=$a ;;
    esac
  done < <(vm 'cat run/session' 2>/dev/null)
  [[ -n ${PROJECT:-} && ${#REPOS[@]} -gt 0 ]] || die "ветки сессии на ВМ не прочитаны — \`stand.sh down\` и \`up\`"
  for r in "${!OVR[@]}"; do
    [[ -n ${BRANCH[$r]:-} ]] || die "--repo $r: репозитория нет в сессии (${REPOS[*]})"
    BRANCH[$r]=${OVR[$r]}
  done
  [[ -n $tests_arg ]] && TESTS=$tests_arg
  USER_REPOS=("${REPOS[@]}")
  [[ -n $TASK_TESTS ]] || TASK_TESTS=tests/$PROJECT/$TASK
  check_branches
  plan_sets

  new_out
  build_mask
  local n
  n=$(vm 'bash run/stand/remote/remote.sh circle') || die "номер круга не получен"
  sl "session $VM_NAME круг $n"
  sl "круг $TASK: проект $PROJECT, тесты $TESTS ($TASK_TESTS), регрессия ${REG_NAMES[*]:-нет}, проверки $([[ $CHECK == 1 && -z $CHECK_SKIP ]] && echo "${CHECK_PROJECTS[*]}" || echo нет); итоги — $OUT"

  local rc
  step code start
  retrying code do_code_inc
  rc=$?
  step code end "$rc"
  ((rc == 0)) || return 2
  timeout --foreground 60 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'bash run/stand/remote/remote.sh shas' >"$OUT/shas" 2>/dev/null ||
    { sl "SHA на ВМ не получены"; return 2; }
  write_session || return 2

  do_build || return 2
  do_pull || return 2
  step clean start
  retrying clean remote_step clean bash run/stand/remote/remote.sh clean
  rc=$?
  step clean end "$rc"
  ((rc == 0)) || return 2
  run_sets
}

# ВМ найдена: включить, если её выключил таймер простоя, дождаться адреса и ssh
vm_online() {
  A2 start "$STATE" 600 2>&1 | sed 's/^/  /' >&2 || return 1
  IP=$(<"$STATE/ip")
  build_mask
  local t0
  t0=$(date +%s)
  until timeout --foreground 15 ssh "${SSH_OPTS[@]}" "e2e@$IP" true >/dev/null 2>&1; do
    (($(date +%s) - t0 < 300)) || return 1
    sleep 5
  done
}

# инкремент (R3): SHA на ВМ — с ВМ; предок новой головы — бандл <старый>..<ветка>, иначе — полный бандл ветки
do_code_inc() {
  ship_stand || return
  local vmshas
  vmshas=$(timeout --foreground 60 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'bash run/stand/remote/remote.sh shas') || return
  vm 'rm -rf run/bundles/inc && mkdir -p run/bundles/inc' || return
  local repo
  if [[ -n $MONO_REPO ]]; then
    send_mono "$vmshas" || return
    [[ -z ${BRANCH[probe]:-} ]] || { send_ref probe "$(repo_path probe)" "${BRANCH[probe]}" probe "$vmshas" || return; }
  else
    for repo in "${REPOS[@]}"; do
      send_ref "$repo" "$(repo_path "$repo")" "${BRANCH[$repo]}" "$repo" "$vmshas" || return
    done
    send_ref e2e "$E2E_REPO" main e2e-main "$vmshas" || return
    [[ $TESTS == main ]] || { send_ref e2e "$E2E_REPO" "$TESTS" e2e "$vmshas" || return; }
  fi
  write_env || return
  ship_live || return
  remote_step code bash run/stand/remote/remote.sh sync
}

# инкремент монорепо: один бандл run/bundles/inc/mono.bundle с изменившимися ref'ами (<старый>..<ветка>);
# переписанная история ветки — полный ref; строки `bundle <метка> …` — по каждому ref'у, метки как в shas
send_mono() {
  local vmshas=$1 repo branch new old line changed=0
  local -a revs=()
  for repo in "${REPOS[@]}" e2e; do
    if [[ $repo == e2e ]]; then
      branch=main; label=e2e-main
    else
      branch=${BRANCH[$repo]}; label=$repo
    fi
    [[ $repo == probe ]] && continue
    new=$(git -C "$MONO_REPO" rev-parse "refs/heads/$branch")
    old=$(awk -v r="$repo" -v b="$branch" '$1 == r && $2 == b {print $3}' <<<"$vmshas")
    [[ $old == "$new" ]] && continue
    if [[ -n $old ]] && git -C "$MONO_REPO" merge-base --is-ancestor "$old" "$new" 2>/dev/null; then
      revs+=("refs/heads/$branch" "^$old"); line="$old..$new"
    else
      revs+=("refs/heads/$branch"); line="full $new"
    fi
    sl "bundle $label $line"
    changed=1
  done
  [[ $TESTS == main ]] || {
    new=$(git -C "$MONO_REPO" rev-parse "refs/heads/$TESTS")
    old=$(awk '$1 == "e2e" && $2 == t {print $3}' -v t="$TESTS" <<<"$vmshas")
    if [[ $old != "$new" ]]; then
      if [[ -n $old ]] && git -C "$MONO_REPO" merge-base --is-ancestor "$old" "$new" 2>/dev/null; then
        revs+=("refs/heads/$TESTS" "^$old"); line="$old..$new"
      else
        revs+=("refs/heads/$TESTS"); line="full $new"
      fi
      sl "bundle e2e $line"
      changed=1
    fi
  }
  ((changed)) || return 0
  git -C "$MONO_REPO" bundle create - "${revs[@]}" 2>/dev/null | vm 'cat > run/bundles/inc/mono.bundle' ||
    { sl "бандл инкремента монорепо не доставлен"; return 2; }
}
send_ref() {
  local repo=$1 path=$2 branch=$3 label=$4 vmshas=$5 old new
  new=$(git -C "$path" rev-parse "refs/heads/$branch")
  old=$(awk -v r="$repo" -v b="$branch" '$1 == r && $2 == b {print $3}' <<<"$vmshas")
  [[ $old == "$new" ]] && return 0
  local -a revs=("refs/heads/$branch") line
  if [[ -n $old ]] && git -C "$path" merge-base --is-ancestor "$old" "$new" 2>/dev/null; then
    revs+=("^$old")
    line="$old..$new"
  else
    line="full $new"
  fi
  git -C "$path" bundle create - "${revs[@]}" 2>/dev/null | vm "cat > run/bundles/inc/$label.bundle" ||
    { sl "бандл $label не доставлен"; return 2; }
  sl "bundle $([[ $label == e2e-main ]] && echo e2e-main || echo "$repo") $line"
}

# ---------- down: удалить ВМ сессии (R1)
cmd_down() {
  MODE=down
  parse_args "$@"
  check_task
  A2 key || exit 2
  new_state
  set_traps
  A2 find "$STATE" "$TASK" session >/dev/null
  case $? in
    0) ;;
    4) die "сессии нет — \`stand.sh up --task $TASK …\`" ;;
    *) die "ВМ сессии не найти: ошибка API" ;;
  esac
  VM_NAME=$(<"$STATE/name")
  sl "down: ВМ сессии $VM_NAME"
  delete_vm
  if [[ -z $DEL_FAILED ]]; then
    rm -f "$STATE/id"
    SESSION_DIR=$E2E_TREE/runs/$TASK/session
    rm -f "$SESSION_DIR/known_hosts" "$SESSION_DIR/lock"
    rmdir "$SESSION_DIR" 2>/dev/null
    RESULT=0
  fi
}

# ---------- collect: итоги после потери связи (R20) — ВМ run задачи (её удалить) или ВМ сессии (оставить)
cmd_collect() {
  MODE=collect
  parse_args "$@"
  check_task
  A2 key || exit 2
  new_state
  set_traps
  local found
  found=$(A2 find "$STATE" "$TASK" run "$VM_ARG")
  case $? in
    0) DELETE_AFTER=1 KNOWN_HOSTS=$STATE/known_hosts ;;
    5) die "у задачи несколько ВМ run: $(tr '\n' ' ' <<<"$found")— выбор \`--vm <имя>\`" ;;
    4)
      [[ -z $VM_ARG ]] || die "ВМ $VM_ARG задачи $TASK нет"
      A2 find "$STATE" "$TASK" session >/dev/null
      case $? in
        0) session_dir; KNOWN_HOSTS=$SESSION_DIR/known_hosts ;;
        4) die "ВМ задачи $TASK нет — итоги не забрать" ;;
        *) die "ВМ задачи не найти: ошибка API" ;;
      esac ;;
    *) die "ВМ задачи не найти: ошибка API" ;;
  esac
  VM_NAME=$(<"$STATE/name")
  local life age
  life=$(A2 life "$STATE") || die "срок ВМ не прочитан"
  read -r age TTL_MIN IDLE_MIN <<<"$life"
  DEADLINE=$(($(date +%s) - age + TTL_MIN * 60))
  ssh_init
  new_out
  sl "collect $TASK: ВМ $VM_NAME$([[ -n $DELETE_AFTER ]] && echo ' (run — после итогов удаляется)'); итоги — $OUT"
  vm_online || die "ВМ $VM_NAME недоступна"
  # наборы на ВМ доходят до конца — ждём не дольше остатка срока
  local rc
  while :; do
    timeout --foreground 30 ssh "${SSH_OPTS[@]}" "e2e@$IP" 'systemctl is-active --quiet e2e-sets' >/dev/null 2>&1
    rc=$?
    ((rc == 0)) || ((rc == 255)) || break
    (($(left) > 120)) || { sl "срок ВМ истекает — наборы не дождались"; break; }
    sleep 15
  done
  collect_out || { sl "итоги не привезены"; return 2; }
  codes_result
}

main() {
  local cmd=${1:-}
  shift || true
  case $cmd in
    run | up | test | down | collect)
      "cmd_$cmd" "$@"
      local rc=$?
      # команда возвращает 2 на ошибке стенда; RESULT — итог тестов, когда наборы прошли до конца
      ((rc == 0)) || RESULT=2
      exit "$RESULT" # EXIT-ловушка: итоги, удаление ВМ (run), код
      ;;
    infra | reap | status) A2 "$cmd" ;;
    *) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
  esac
}

main "$@"
