# Общая часть lab/gitea/*.sh (источник через source; сам ничего не делает). Должен лежать рядом со скриптами на ВМ.

# --- путь внутри контейнера -> путь на хосте, по реальным bind-mount из compose.yaml (./data:/var/lib/gitea,
# ./config:/etc/gitea). Функция читает compose.yaml, а не предполагает схему: если mount изменится, backup/restore
# последуют за ним. Аргумент — абсолютный путь в контейнере; stdout — путь на хосте, пусто + rc 1, если mount нет.
gitea_host_path() {   # gitea_host_path <compose.yaml> <путь в контейнере>
  local compose=$1 cpath=$2 line src dst
  [[ $cpath == /* ]] || return 1
  while IFS= read -r line; do
    line=${line#"${line%%[![:space:]]*}"}                       # ltrim
    [[ $line == -*\ *:* && $line != *"ro"* ]] || continue       # "- ./data:/var/lib/gitea" (не :ro)
    src=${line#- }; dst=${src#*:}; src=${src%%:*}
    [[ $src == ./* ]] || continue
    if [[ $cpath == "$dst" || $cpath == "$dst"/* ]]; then
      printf '%s/%s\n' "${src#./}" "${cpath#"$dst"}" | sed 's#/*$##; s#^\./##; s#//#/#g'
      return 0
    fi
  done <"$compose"
  return 1
}

# --- значение ключа app.ini в секции [section] (первое совпадение, без кавычек/инлайн-комментариев).
gitea_ini_key() {   # gitea_ini_key <app.ini> <section> <key>
  awk -v s="[$2]" -v k="$3" '
    /^\[/ { insec = ($0 == s); next }
    insec && $0 ~ "^[[:space:]]*"k"[[:space:]]*=" { sub(/^[^=]*=[[:space:]]*/, ""); sub(/[[:space:]]*;.*/, ""); gsub(/^["'\'']|["'\'']$/, ""); print; exit }' "$1"
}

# --- путь SQLite Gitea на хосте: из реального app.ini ([database] PATH) + mount compose; иначе rc 1.
gitea_db_host_path() {   # gitea_db_host_path <GITEA_HOME>
  local ini=$1/config/app.ini cpath
  cpath=$(gitea_ini_key "$ini" database PATH) || return 1
  [[ -n $cpath ]] || return 1
  gitea_host_path "$1/compose.yaml" "$cpath"
}
