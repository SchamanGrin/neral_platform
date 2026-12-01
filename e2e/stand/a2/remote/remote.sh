#!/usr/bin/env bash
# Шаги стенда на временной ВМ (`stand.sh` вызывает по ssh): remote.sh <шаг>.
# Окружение прогона — ~/run/env (пишет stand.sh): проект, ветки, наборы, аргументы pytest. Итоги — ~/run/out.
# Сессия отладки (`up`, `test`) живёт на ВМ между кругами: SHA последней сборки — ~/run/built/, базовый слепок
# ресурсов Docker — ~/run/base/, ветки сессии — ~/run/session, номер круга — ~/run/circle.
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
# монорепо: один клон $RUN/mono, рабочее дерево на ветку — $RUN/wt/<ветка>; проект — подкаталог рабочего дерева
# (e2e — $E2E_SUBTREE внутри него); отдельные бандлы (probe) — как раньше
tree() {
  if [[ -n ${MONO_REPO:-} && $1 != probe ]]; then
    case $1 in
      e2e-main) echo "$RUN/wt/main/${E2E_SUBTREE:-.}" ;;
      e2e) echo "$(wt_dir "$TESTS_BRANCH")/${E2E_SUBTREE:-.}" ;;
      *) echo "$(wt_dir "${BRANCH[$1]:-main}")/$1" ;;
    esac
    return
  fi
  echo "$RUN/$1"
}
# каталог рабочего дерева ветки монорепо: $RUN/wt/<ветка>, `/` в имени ветки — `__`
wt_dir() { echo "$RUN/wt/${1//\//__}"; }

# рецепт проекта: функции prepare, build, check, test_env (необязательные)
load_recipe() {
  # shellcheck source=/dev/null
  . "$RUN/stand/recipes/$PROJECT.sh"
}

has_fn() { declare -F "$1" >/dev/null; }

# каталоги, которые `clean -fdx` при смене ветки сохраняет (R3): venv и KEEP рецепта репозитория
keep_args() {
  local -a KEEP=() args=(-e .venv)
  if [[ -f $RUN/stand/recipes/$1.sh ]]; then
    # shellcheck source=/dev/null
    KEEP=($(. "$RUN/stand/recipes/$1.sh"; printf '%s\n' "${KEEP[@]}"))
  fi
  local k
  for k in "${KEEP[@]}"; do args+=(-e "$k"); done
  printf '%s\n' "${args[@]}"
}

step_code() {
  # повтор шага после обрыва (R19) — с чистого места
  local repo
  if [[ -n ${MONO_REPO:-} ]]; then
    step_code_mono
    return
  fi
  for repo in "${REPOS[@]}"; do rm -rf "$(tree "$repo")"; done
  rm -rf "$(tree e2e-main)" "$(tree e2e)"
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

# монорепо: одно голое хранилище $RUN/mono из mono.bundle (все ветки бандла — в refs/heads), рабочие дерева
# $RUN/wt/<ветка> — на ветки проектов, тестов и main; внешние репозитории (probe) — клоны, как раньше
step_code_mono() {
  local repo branch b="$RUN/bundles/mono.bundle"
  rm -rf "$RUN/mono" "$RUN/wt"
  git bundle list-heads "$b" >/dev/null
  git clone -q --bare "$b" "$RUN/mono"
  mkdir -p "$RUN/wt"
  mono_worktree main
  for repo in "${REPOS[@]}"; do
    [[ $repo == probe || $repo == e2e ]] && continue
    branch=${BRANCH[$repo]}
    mono_worktree "$branch"
    info "$repo: $(git -C "$(tree "$repo")" log -1 --format='%h %s') ($branch)"
  done
  [[ $TESTS_BRANCH == main ]] || mono_worktree "$TESTS_BRANCH"
  info "e2e: $(git -C "$(tree e2e-main)" log -1 --format='%h %s') (main)"
  for repo in "${REPOS[@]}"; do
    [[ $repo == probe ]] || continue
    b="$RUN/bundles/$repo.bundle"
    git bundle list-heads "$b" >/dev/null
    branch=${BRANCH[$repo]}
    rm -rf "$(tree "$repo")"
    git clone -q -b "$branch" "$b" "$(tree "$repo")"
    [[ $branch == main ]] || git -C "$(tree "$repo")" branch -q main origin/main
    info "$repo: $(git -C "$(tree "$repo")" log -1 --format='%h %s')"
  done
}
# рабочее дерево ветки монорепо из голого хранилища (если его ещё нет)
mono_worktree() {
  local wt
  wt=$(wt_dir "$1")
  [[ -d $wt ]] && return 0
  git -C "$RUN/mono" worktree add -q "$wt" "$1"
}

# инкремент (R3): бандлы run/bundles/inc/<метка>.bundle — метка репозитория проекта, `e2e` (ветка тестов) или
# `e2e-main`; в монорепо — `mono` (все изменившиеся ветки разом) и `probe`. fetch в refs/stand/*, рабочее дерево —
# на новую голову, чистка без сохраняемых каталогов
step_sync() {
  local b label dir branch
  for b in "$RUN"/bundles/inc/*.bundle; do
    [[ -e $b ]] || continue
    label=$(basename "$b" .bundle)
    if [[ $label == mono ]]; then step_sync_mono "$b"; continue; fi
    case $label in
      e2e-main) dir=$(tree e2e-main) branch=main ;;
      e2e) dir=$(tree e2e-main) branch=$TESTS_BRANCH ;;
      *) dir=$(tree "$label") branch=${BRANCH[$label]} ;;
    esac
    git -C "$dir" fetch -q -f "$b" "refs/heads/*:refs/stand/*"
    case $label in
      e2e)
        if [[ -d $(tree e2e) ]]; then
          git -C "$(tree e2e)" checkout -q -f -B "$branch" "refs/stand/$branch"
          git -C "$(tree e2e)" clean -q -fdx -e .venv
        else
          git -C "$dir" worktree add -q -f -B "$branch" "$(tree e2e)" "refs/stand/$branch"
        fi ;;
      *)
        git -C "$dir" checkout -q -f -B "$branch" "refs/stand/$branch"
        mapfile -t keep < <(keep_args "${label%-main}")
        git -C "$dir" clean -q -fdx "${keep[@]}" ;;
    esac
    info "$label: $(git -C "$dir" log -1 --format='%h %s' "refs/stand/$branch")"
    rm -f "$b"
  done
}

# инкремент монорепо: бандл — в refs/stand/* хранилища; каждое рабочее дерево ветки — на новую голову, новой ветке
# проектов/тестов — новое рабочее дерево. Чистка всего дерева с сохраняемыми каталогами относительно проекта задачи
# (KEEP рецепта — в <проект>/), venv и build e2e — тоже
step_sync_mono() {
  local b=$1 branch wt repo k
  git -C "$RUN/mono" fetch -q -f "$b" 'refs/heads/*:refs/stand/*'
  local -a keep=(-e "${E2E_SUBTREE:+$E2E_SUBTREE/}.venv" -e "${E2E_SUBTREE:+$E2E_SUBTREE/}build")
  while IFS= read -r k; do [[ -n $k ]] && keep+=(-e "$PROJECT/$k"); done < <(mono_keep "$PROJECT")
  # ветки круга, которых ещё нет в рабочих деревьях (смена --repo/--tests): ветка в хранилище — из refs/stand
  for branch in "${BRANCH[@]}" "$TESTS_BRANCH"; do
    [[ -d $(wt_dir "$branch") ]] && continue
    git -C "$RUN/mono" rev-parse -q --verify "refs/heads/$branch" >/dev/null && continue
    git -C "$RUN/mono" rev-parse -q --verify "refs/stand/$branch" >/dev/null || continue
    git -C "$RUN/mono" update-ref "refs/heads/$branch" "refs/stand/$branch"
  done
  for wt in "$RUN"/wt/*; do
    branch=$(git -C "$wt" symbolic-ref -q --short HEAD 2>/dev/null) || continue
    git -C "$RUN/mono" rev-parse -q --verify "refs/stand/$branch" >/dev/null || continue
    git -C "$wt" checkout -q -f -B "$branch" "refs/stand/$branch"
    git -C "$wt" clean -q -fdx "${keep[@]}"
    info "$branch: $(git -C "$wt" log -1 --format='%h %s')"
  done
  for branch in "${BRANCH[@]}" "$TESTS_BRANCH"; do
    [[ $branch == main || -d $(wt_dir "$branch") ]] && continue
    git -C "$RUN/mono" rev-parse -q --verify "refs/heads/$branch" >/dev/null || continue
    mono_worktree "$branch"
    info "$branch: $(git -C "$(wt_dir "$branch")" log -1 --format='%h %s') (новое рабочее дерево)"
  done
  rm -f "$b"
}
# KEEP рецепта проекта — путь на строке (монорепо: clean идёт от корня дерева, step_sync_mono добавляет <проект>/)
mono_keep() {
  local -a KEEP=()
  [[ -f $RUN/stand/recipes/$1.sh ]] && KEEP=($(. "$RUN/stand/recipes/$1.sh"; printf '%s\n' "${KEEP[@]}"))
  printf '%s\n' "${KEEP[@]}"
}

# SHA на ВМ (R3, В8): `<репо> <ветка> <SHA>`, ветки тестов — `e2e <ветка> <SHA>`
step_shas() {
  local repo
  for repo in "${REPOS[@]}"; do
    [[ $repo == e2e ]] && continue
    [[ -d $(tree "$repo") ]] && echo "$repo ${BRANCH[$repo]} $(git -C "$(tree "$repo")" rev-parse HEAD)"
  done
  echo "e2e main $(git -C "$(tree e2e-main)" rev-parse HEAD)"
  [[ $TESTS_BRANCH == main ]] || echo "e2e $TESTS_BRANCH $(git -C "$(tree e2e)" rev-parse HEAD)"
}

# что собрать (R4): `recipe` — ветка проекта не совпадает с последней успешной сборкой, `fakehost` — lib/fakehost
step_build_plan() {
  load_recipe
  local built=$RUN/built
  if has_fn build && [[ $(cat "$built/$PROJECT" 2>/dev/null) != "$(git -C "$(tree "$PROJECT")" rev-parse HEAD)" ]]; then
    echo recipe
  fi
  [[ $(cat "$built/fakehost" 2>/dev/null) != "$(fakehost_tree)" ]] && echo fakehost
  return 0
}

# SHA последней успешной сборки пишется только после неё: обрыв до конца не даёт ложного skip (R4)
step_build_one() {
  mkdir -p "$RUN/built"
  case $1 in
    recipe)
      step_recipe build
      git -C "$(tree "$PROJECT")" rev-parse HEAD >"$RUN/built/$PROJECT" ;;
    fakehost)
      step_fakehost
      fakehost_tree >"$RUN/built/fakehost" ;;
  esac
}

# базовый слепок ресурсов Docker после `up` (R5)
docker_names() {
  case $1 in
    containers) docker ps -a --format '{{.Names}}' ;;
    volumes) docker volume ls -q ;;
    networks) docker network ls --format '{{.Name}}' ;;
  esac | sort
}
step_base() {
  mkdir -p "$RUN/base"
  local k
  for k in containers volumes networks; do docker_names "$k" >"$RUN/base/$k"; done
  info "базовый слепок: контейнеров $(wc -l <"$RUN/base/containers"), томов $(wc -l <"$RUN/base/volumes"), сетей $(wc -l <"$RUN/base/networks")"
}

# чистка перед кругом (R5): `reset` рецепта, всё, чего нет в слепке, каталоги --basetemp; prune не трогаем
step_clean() {
  load_recipe
  if has_fn reset; then (cd "$(tree "$PROJECT")" && reset); fi
  local k n extra
  for k in containers networks volumes; do
    extra=$(comm -23 <(docker_names "$k") "$RUN/base/$k")
    [[ -n $extra ]] || continue
    n=$(wc -l <<<"$extra")
    info "чистка: $k не из слепка — $n: $(tr '\n' ' ' <<<"$extra")"
    case $k in
      containers) xargs -r docker rm -f <<<"$extra" >/dev/null || true ;;
      networks) xargs -r docker network rm <<<"$extra" >/dev/null || true ;;
      volumes) xargs -r docker volume rm -f <<<"$extra" >/dev/null || true ;;
    esac
  done
  sudo rm -rf "$RUN/tmp" "$RUN/live.log"
  mkdir -p "$RUN/tmp"
  find "$OUT" -mindepth 1 -maxdepth 1 ! -name .mem -exec rm -rf {} +
  local left=''
  for k in containers networks volumes; do
    extra=$(comm -23 <(docker_names "$k") "$RUN/base/$k")
    [[ -n $extra ]] && left+="$k: $(tr '\n' ' ' <<<"$extra"); "
  done
  if [[ -n $left ]]; then
    info "чистка круга не удалила: $left"
    exit 2
  fi
  info "чистка: окружение — как базовый слепок"
}

step_circle() {
  local n
  n=$(($(cat "$RUN/circle" 2>/dev/null || echo 0) + 1))
  echo "$n" >"$RUN/circle"
  echo "$n"
}

step_prepare() {
  # память (МБ) и средняя загрузка за минуту раз в 5 с — для выбора тарифа (R11); повтор шага (R19) — без второго
  systemctl is-active --quiet e2e-mem || sudo systemd-run --unit=e2e-mem --quiet --collect bash -c \
    "while :; do echo \$(awk '/MemTotal/{t=\$2}/MemAvailable/{a=\$2}END{print int((t-a)/1024)}' /proc/meminfo) \$(cut -d' ' -f1 /proc/loadavg) >>'$OUT/.mem'; sleep 5; done"
  info "apt: пакеты хоста для тестов"
  "${APT[@]}" update
  "${APT[@]}" install "${HOST_PKGS[@]}"
  # кэш сборки между кругами сессии живёт, его размер ограничен по диску ВМ (R5, В1); до установки Docker —
  # демон стартует уже с ним
  local gc='{"builder": {"gc": {"enabled": true, "defaultKeepStorage": "12GB"}}}'
  if [[ $(sudo cat /etc/docker/daemon.json 2>/dev/null) != "$gc" ]]; then
    sudo install -m 0755 -d /etc/docker
    sudo tee /etc/docker/daemon.json >/dev/null <<<"$gc"
    if command -v docker >/dev/null; then sudo systemctl restart docker; fi
  fi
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
  info "venv тестов: pytest, httpx, pytest-xdist"
  python3 -m venv "$RUN/venv"
  "$RUN/venv/bin/pip" install -q pytest httpx pytest-xdist==3.8.0
  "$RUN/venv/bin/pytest" --version
}

step_recipe() {
  load_recipe
  cd "$(tree "$PROJECT")"
  "$1"
}

fakehost_dir() {
  local lib
  lib=$(tree "$TASK_TREE")/lib/fakehost
  [[ -d $lib ]] || lib=$(tree e2e-main)/lib/fakehost
  echo "$lib"
}
# хеш дерева lib/fakehost — признак «образ надо пересобрать» (R4); путь в репозитории — с префиксом e2e монорепо
fakehost_tree() {
  local lib
  lib=$(fakehost_dir)
  git -C "$lib" rev-parse "HEAD:${E2E_SUBTREE:+$E2E_SUBTREE/}lib/fakehost" 2>/dev/null || echo none
}

step_fakehost() {
  docker build -q -t neral-e2e/fakehost:local "$(fakehost_dir)"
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
  for p in "${REG_DIRS[@]}"; do dirs+=("$(tree e2e-main)/$p"); done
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

# окружение тестов: пути репозиториев на ВМ и переменные рецепта (в монорепо проекты — подкаталоги дерева main,
# ветки этих проектов в `run` всё равно main: cmd_run/cmd_up добавляют devops и demo с main)
test_env() {
  REPORTS_REPO=$(tree reports) DEVOPS_REPO=$(tree devops) DEMO_REPO=$(tree demo) GATEWAY_REPO=$(tree gw)
  E2E_REPO=$(tree "$TASK_TREE")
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

# наборы одновременно (R10); события — строки «== EVENT <набор> start|end [код]» в live.log
step_sets() {
  local live=$RUN/live.log
  : >"$OUT/codes"
  mkdir -p "$RUN/tmp" "$OUT/logs"
  rm -f "$RUN"/tmp/.par-*
  # конец наборов — и при обрыве скрипта (путь подставлен сразу: локальная переменная к выходу уже не видна)
  trap "echo '== EVENT all done' >>'$live'" EXIT
  test_env
  export STAND_LIVE=$live STAND_LOGS=$OUT/logs PYTHONPATH=$RUN/stand/remote${PYTHONPATH:+:$PYTHONPATH}
  SETS=(task)
  ((${#REG_DIRS[@]})) && SETS+=(regression)
  ((${#CHECK_PROJECTS[@]})) && SETS+=(check)
  echo "${#SETS[@]}" >"$OUT/planned"
  one() {
    local name=$1 dir=$2
    shift 2
    echo "== EVENT $name start" >>"$live"
    set +e
    (cd "$dir" && "$@") 2>&1 | tee "$OUT/$name.log" | sed -u "s/^/[$name] /" >>"$live"
    local rc=${PIPESTATUS[0]}
    set -e
    touch "$RUN/tmp/.par-$name"             # барьер монопольного прохода: на ошибке набора — тоже
    echo "$name=$rc" >>"$OUT/codes"
    echo "== EVENT $name end $rc" >>"$live"
  }
  local pids=()
  one task "$(tree "$TASK_TREE")" bash "$RUN/stand/remote/remote.sh" pyset task "$TASK_TESTS" "${PYTEST_ARGS[@]}" &
  pids+=($!)
  if ((${#REG_DIRS[@]})); then
    one regression "$(tree e2e-main)" bash "$RUN/stand/remote/remote.sh" pyset regression "${REG_DIRS[@]}" &
    pids+=($!)
  fi
  if ((${#CHECK_PROJECTS[@]})); then
    one check "$(tree "$PROJECT")" bash "$RUN/stand/remote/remote.sh" recipe-check &
    pids+=($!)
  fi
  for p in "${pids[@]}"; do wait "$p" || true; done
  trap - EXIT
  echo "== EVENT all done" >>"$live"
}

# воркеры набора (R11): явный --workers — как задан; иначе 4, если все каталоги набора — с проверенной изоляцией
VERIFIED=(tests/reports)
set_workers() {
  if [[ -n ${WORKERS:-} ]]; then echo "$WORKERS"; return; fi
  local d v ok
  for d in "$@"; do
    [[ $d == -* ]] && continue
    ok=''
    for v in "${VERIFIED[@]}"; do [[ $d == "$v" || $d == "$v"/* ]] && ok=1; done
    [[ -n $ok ]] || { echo 0; return; }
  done
  echo 4
}

# набор pytest (R11, R12): сбор → параллельный проход (-n, loadscope) → монопольный после параллельных частей всех
# наборов → один junit-xml → сверка состава с собранным; таймаут сессии — до конца срока ВМ
step_pyset() {
  local name=$1
  shift
  local -a sel=("$@") dirs=()
  local a
  for a in "${sel[@]}"; do [[ $a == -* ]] && break; dirs+=("$a"); done
  local workers
  workers=$(set_workers "${dirs[@]}")
  local py=$RUN/venv/bin/pytest tmp=$RUN/tmp
  local -a base=(-p no:cacheprovider -p stand_plugin)
  export STAND_SET=$name
  set +e
  "$py" "${base[@]}" --collect-only -q "${sel[@]}" >"$tmp/$name.collected" 2>&1
  local nx=0
  if ((workers > 0)); then
    "$py" "${base[@]}" --collect-only -q -m exclusive "${sel[@]}" >"$tmp/$name.exclusive" 2>&1
    nx=$(grep -c '::' "$tmp/$name.exclusive")
  fi
  local lim=$((${DEADLINE:-0} - $(date +%s) - 120))
  ((lim > 60)) || lim=60
  local rc rc2=0 xmls=()
  if ((workers > 0)); then
    echo "набор $name: воркеров $workers (--dist loadscope), монопольных тестов $nx"
    timeout -k 30 "$lim" "$py" "${base[@]}" -v --durations=20 -n "$workers" --dist loadscope -m 'not exclusive' \
      --basetemp="$tmp/$name" --junit-xml="$OUT/$name.par.xml" "${sel[@]}"
    rc=$?
    ((rc == 5 && nx > 0)) && rc=0              # все тесты набора — монопольные
    xmls+=("$OUT/$name.par.xml")
  else
    timeout -k 30 "$lim" "$py" "${base[@]}" -v -s --durations=20 \
      --basetemp="$tmp/$name" --junit-xml="$OUT/$name.xml" "${sel[@]}"
    rc=$?
  fi
  touch "$tmp/.par-$name"
  if ((nx > 0)); then
    # ждём параллельные части всех наборов прогона (их список — SETS родителя, в run/out/planned — число)
    while (($(find "$tmp" -maxdepth 1 -name '.par-*' | wc -l) < $(cat "$OUT/planned"))); do sleep 2; done
    echo "== EVENT exclusive start" >>"$STAND_LIVE"
    lim=$((${DEADLINE:-0} - $(date +%s) - 120))
    ((lim > 60)) || lim=60
    flock "$tmp/.exclusive.lock" timeout -k 30 "$lim" "$py" "${base[@]}" -v -s --durations=20 -m exclusive \
      --basetemp="$tmp/$name-exclusive" --junit-xml="$OUT/$name.exclusive.xml" "${sel[@]}"
    rc2=$?
    echo "== EVENT exclusive end $rc2" >>"$STAND_LIVE"
    xmls+=("$OUT/$name.exclusive.xml")
  fi
  if ((${#xmls[@]})); then
    python3 -I "$RUN/stand/remote/junit.py" merge "$OUT/$name.xml" "${xmls[@]}" && rm -f "${xmls[@]}"
  fi
  if ((rc == 124 || rc == 137 || rc2 == 124 || rc2 == 137)); then
    echo "набор $name: таймаут сессии pytest (срок ВМ) — итог по junit-xml, код 2"
    exit 2
  fi
  ((rc2 > rc)) && rc=$rc2
  if [[ -f $OUT/$name.xml ]] && ! python3 -I "$RUN/stand/remote/junit.py" verify "$OUT/$name.xml" "$tmp/$name.collected"; then
    exit 2
  fi
  exit "$rc"
}

step_recipe_check() {
  local p rc=0
  for p in "${CHECK_PROJECTS[@]}"; do
    if [[ ! -f $RUN/stand/recipes/$p.sh ]]; then
      echo "== $p: рецепта нет — проверок нет (skip)"
      continue
    fi
    echo "== проверки $p"
    # shellcheck source=/dev/null
    (. "$RUN/stand/recipes/$p.sh" && cd "$(tree "$p")" && if has_fn check; then check; else echo "рецепт $p: проверок нет (skip)"; fi) || rc=1
  done
  return "$rc"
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
  # шаг подготовки под замком ВМ; вывод — ещё и в run/logs/<шаг>.log: tee -p не умирает от обрыва ssh, шаг доходит
  # до конца, а повтор после обрыва (R19) ждёт его на замке
  logged)
    name=$2
    shift 2
    mkdir -p "$RUN/logs"
    exec 9>"$RUN/.step.lock"
    flock 9
    set +e
    "$@" 2>&1 | tee -p -a "$RUN/logs/$name.log"
    exit "${PIPESTATUS[0]}" ;;
  code) step_code ;;
  prepare) step_prepare ;;
  recipe) step_recipe "$2" ;;
  recipe-check) step_recipe_check ;;
  fakehost) step_fakehost ;;
  pull) step_pull ;;
  sets) step_sets ;;
  pyset) shift; step_pyset "$@" ;;
  sync) step_sync ;;
  shas) step_shas ;;
  build-plan) step_build_plan ;;
  build-one) step_build_one "$2" ;;
  base) step_base ;;
  clean) step_clean ;;
  circle) step_circle ;;
  info) step_info ;;
  *) echo "remote.sh: неизвестный шаг ${1:-}" >&2; exit 2 ;;
esac
