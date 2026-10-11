#!/usr/bin/env bash
# Шаги стенда на временной ВМ (`stand.sh` вызывает по ssh): remote.sh <шаг>.
# Окружение прогона — ~/run/env (пишет stand.sh): проект, ветки, наборы, аргументы pytest. Итоги — ~/run/out.
set -Eeuo pipefail
RUN=$HOME/run
OUT=$RUN/out
# shellcheck source=/dev/null
. "$RUN/env"
mkdir -p "$OUT"

DOCKER_VERSION=29.8.2          # тот же Docker CE, что на демо-машине (devops servers/a2-demo/setup.sh)
APT=(sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get -o DPkg::Lock::Timeout=600 -y -q)
HOST_PKGS=(make python3.12-venv git curl ca-certificates jq
  libatk1.0-0t64 libatk-bridge2.0-0t64 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2t64
  libatspi2.0-0t64 libnss3 libcups2t64 libxkbcommon0 libpango-1.0-0 libcairo2 fontconfig fonts-liberation poppler-utils)

info() { printf '%s\n' "$*"; }

# путь рабочего дерева репозитория на ВМ
tree() { echo "$RUN/$1"; }

# рецепт проекта: функции prepare, build, check, test_env (необязательные)
load_recipe() {
  # shellcheck source=/dev/null
  . "$RUN/stand/recipes/$PROJECT.sh"
}

has_fn() { declare -F "$1" >/dev/null; }

step_code() {
  for repo in "${REPOS[@]}"; do
    local b="$RUN/bundles/$repo.bundle" dir branch
    git bundle list-heads "$b" >/dev/null
    if [[ $repo == e2e ]]; then
      dir=$(tree e2e-main)
      git clone -q -b main "$b" "$dir"
      if [[ $TESTS_BRANCH != main ]]; then
        git -C "$dir" worktree add -q -b "$TESTS_BRANCH" "$(tree e2e)" "origin/$TESTS_BRANCH"
      fi
      continue
    fi
    branch=${BRANCH[$repo]}
    dir=$(tree "$repo")
    git clone -q -b "$branch" "$b" "$dir"
    [[ $branch == main ]] || git -C "$dir" branch -q main origin/main
  done
  for repo in "${REPOS[@]}"; do
    [[ $repo == e2e ]] && continue
    info "$repo: $(git -C "$(tree "$repo")" log -1 --format='%h %s')"
  done
  info "e2e: $(git -C "$(tree e2e-main)" log -1 --format='%h %s') (main)"
}

step_prepare() {
  # память (МБ) и средняя загрузка за минуту раз в 5 с — для выбора тарифа (R11)
  sudo systemd-run --unit=e2e-mem --quiet --collect bash -c \
    "while :; do echo \$(awk '/MemTotal/{t=\$2}/MemAvailable/{a=\$2}END{print int((t-a)/1024)}' /proc/meminfo) \$(cut -d' ' -f1 /proc/loadavg) >>'$OUT/.mem'; sleep 5; done"
  info "apt: пакеты хоста для тестов"
  "${APT[@]}" update
  "${APT[@]}" install "${HOST_PKGS[@]}"
  if ! command -v docker >/dev/null; then
    info "Docker CE $DOCKER_VERSION из apt-репозитория Docker"
    sudo install -m 0755 -d /etc/apt/keyrings
    sudo curl -fsSL --retry 3 https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    sudo chmod a+r /etc/apt/keyrings/docker.asc
    sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<SRC
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Signed-By: /etc/apt/keyrings/docker.asc
SRC
    "${APT[@]}" update
    local v
    # без раннего exit в awk: при pipefail он обрывает madison (SIGPIPE, код 141)
    v=$(apt-cache madison docker-ce | awk -v want="$DOCKER_VERSION" '!v && $3 ~ ("^5:" want "-") {v = $3} END {print v}')
    [[ -n $v ]] || { info "нет docker-ce $DOCKER_VERSION в репозитории Docker; есть: $(apt-cache madison docker-ce | awk 'NR<=5 {printf "%s ", $3}')"; exit 1; }
    "${APT[@]}" install "docker-ce=$v" "docker-ce-cli=$v" containerd.io docker-buildx-plugin docker-compose-plugin
    sudo usermod -aG docker "$USER"
  fi
  info "$(docker --version 2>/dev/null || sudo docker --version)"
  info "venv тестов: pytest, httpx"
  python3 -m venv "$RUN/venv"
  "$RUN/venv/bin/pip" install -q pytest httpx
  "$RUN/venv/bin/pytest" --version
}

step_recipe() {
  load_recipe
  cd "$(tree "$PROJECT")"
  "$1"
}

step_fakehost() {
  local lib
  lib=$(tree "$TASK_TREE")/lib/fakehost
  [[ -d $lib ]] || lib=$(tree e2e-main)/lib/fakehost
  docker build -q -t neral-e2e/fakehost:local "$lib"
}

hub_remaining() {
  local token
  token=$(curl -fsS --max-time 20 "https://auth.docker.io/token?service=registry.docker.io&scope=repository:ratelimitpreview/test:pull" | jq -r .token) || { echo "?"; return; }
  curl -fsSI --max-time 20 -H "Authorization: Bearer $token" \
    https://registry-1.docker.io/v2/ratelimitpreview/test/manifests/latest |
    awk -F'[:;]' 'tolower($1)=="ratelimit-remaining"{gsub(/ /,"",$2); r=$2} END{print (r=="" ? "?" : r)}'
}

step_pull() {
  info "Docker Hub: остаток анонимного лимита до pull — $(hub_remaining)"
  local dirs=("$(tree "$PROJECT")" "$(tree "$TASK_TREE")/lib" "$(tree "$TASK_TREE")/$TASK_TESTS")
  for p in "${REGRESSION[@]}"; do dirs+=("$(tree e2e-main)/tests/$p"); done
  local list
  list=$(python3 -I "$RUN/stand/remote/images.py" "${dirs[@]}")
  mapfile -t images <<<"$list"
  [[ -n ${images[0]:-} ]] || images=()
  local n=0
  for img in "${images[@]}"; do
    if docker image inspect "$img" >/dev/null 2>&1; then continue; fi
    info "pull $img"
    docker pull -q "$img" >/dev/null
    n=$((n + 1))
  done
  info "образов скачано: $n из ${#images[@]} найденных в коде"
  info "Docker Hub: остаток анонимного лимита после pull — $(hub_remaining)"
}

# окружение тестов: пути репозиториев на ВМ и переменные рецепта
test_env() {
  REPORTS_REPO=$RUN/reports DEVOPS_REPO=$RUN/devops DEMO_REPO=$RUN/demo GATEWAY_REPO=$RUN/gw
  E2E_REPO=$RUN/$TASK_TREE
  export REPORTS_REPO DEVOPS_REPO DEMO_REPO GATEWAY_REPO E2E_REPO
  load_recipe
  # платный прогон: stand.sh --live-env кладёт LLM_* и E2E_LIVE_* в файл на ВМ
  if [[ -f $RUN/live.env ]]; then
    while IFS= read -r kv; do [[ -n $kv ]] && export "${kv?}"; done <"$RUN/live.env"
    export E2E_LIVE=1
  fi
  if has_fn test_env_vars; then
    while IFS= read -r kv; do [[ -n $kv ]] && export "${kv?}"; done < <(cd "$(tree "$PROJECT")" && test_env_vars)
  fi
}

# три набора одновременно (R10); события — строки «== EVENT <набор> start|end [код]» в live.log
step_sets() {
  local live=$RUN/live.log
  : >"$OUT/codes"
  # конец наборов — и при обрыве скрипта (путь подставлен сразу: локальная переменная к выходу уже не видна)
  trap "echo '== EVENT all done' >>'$live'" EXIT
  test_env
  one() {
    local name=$1 dir=$2
    shift 2
    echo "== EVENT $name start" >>"$live"
    set +e
    (cd "$dir" && "$@") 2>&1 | tee "$OUT/$name.log" | sed -u "s/^/[$name] /" >>"$live"
    local rc=${PIPESTATUS[0]}
    set -e
    echo "$name=$rc" >>"$OUT/codes"
    echo "== EVENT $name end $rc" >>"$live"
  }
  local pids=()
  one task "$(tree "$TASK_TREE")" "$RUN/venv/bin/pytest" -v -s -p no:cacheprovider --basetemp="$RUN/tmp/task" \
    --junit-xml="$OUT/task.xml" "$TASK_TESTS" "${PYTEST_ARGS[@]}" &
  pids+=($!)
  if ((${#REGRESSION[@]})); then
    local sel=()
    for p in "${REGRESSION[@]}"; do sel+=("tests/$p"); done
    one regression "$(tree e2e-main)" "$RUN/venv/bin/pytest" -v -s -p no:cacheprovider --basetemp="$RUN/tmp/regression" \
      --junit-xml="$OUT/regression.xml" "${sel[@]}" &
    pids+=($!)
  fi
  if [[ $CHECK == 1 ]]; then
    one check "$(tree "$PROJECT")" bash "$RUN/stand/remote/remote.sh" recipe-check &
    pids+=($!)
  fi
  for p in "${pids[@]}"; do wait "$p" || true; done
  trap - EXIT
  echo "== EVENT all done" >>"$live"
}

step_recipe_check() {
  load_recipe
  if has_fn check; then
    check
  else
    echo "рецепт $PROJECT: проверок нет (skip)"
  fi
}

step_info() {
  {
    echo "flavor=$FLAVOR"
    if [[ -s $OUT/.mem ]]; then
      echo "mem_peak_mb=$(sort -n -k1,1 "$OUT/.mem" | tail -1 | cut -d' ' -f1)"
      LC_ALL=C awk 'NF == 2 {n++; s += $2; if ($2 > m) m = $2} END {if (n) printf "load1_peak=%.1f\nload1_avg=%.1f\n", m, s / n}' "$OUT/.mem"
    fi
    echo "mem_total_mb=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)"
    echo "cpus=$(nproc)"
    echo "docker=$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo -)"
    echo "compose=$(docker compose version --short 2>/dev/null || echo -)"
    echo "images:"
    docker images --format '  {{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' 2>/dev/null | sort
  } >"$OUT/vm"
  rm -f "$OUT/.mem"
}

case ${1:-} in
  code) step_code ;;
  prepare) step_prepare ;;
  recipe) step_recipe "$2" ;;
  recipe-check) step_recipe_check ;;
  fakehost) step_fakehost ;;
  pull) step_pull ;;
  sets) step_sets ;;
  info) step_info ;;
  *) echo "remote.sh: неизвестный шаг ${1:-}" >&2; exit 2 ;;
esac
