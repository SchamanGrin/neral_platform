---
name: remove-demo-scenario
description: Снятие демосценария Neral demo platform с показа или полное удаление вместе с кодом — через neral drop / neral remove или ручку API DELETE /api/admin/scenarios/<id>. Используй, когда просят удалить, снять, убрать, выключить демо или демосценарий, почистить тестовый сценарий.
---

# Удаление демосценария

Удаление необратимо для данных (пересборка вернёт их только из кода и seed), а `remove` — и для кода вне git.
Поэтому: сначала выясни, что именно удалять, покажи человеку, что пропадёт, и получи явное «да» на этот id.
Исключение — сценарий, который ты сам создал в этой же задаче как временный (тестовый) и так его назвал.

## 1. Что удалять

| Задача | Способ | Что пропадает | Что остаётся |
| --- | --- | --- | --- |
| Снять с показа, код оставить | `neral drop <id>` | схемы `<id>_raw`, `<id>_mart` и staging, запись реестра, файлы виджетов (geo) | `scenarios/<id>/` — `neral build <id>` вернёт |
| Удалить сценарий целиком | `neral remove <id> --yes` | то же + каталог `scenarios/<id>/` | история git, если каталог был закоммичен |
| Снять с показа без доступа к `gen` (другой хост, только HTTP) | ручка `DELETE /api/admin/scenarios/<id>` с заголовком `X-Admin-Token` | как `drop` | код |

Не удаляй `_template` (скелет `neral new`) и `aurevia` без прямого указания человека именно на них.
По умолчанию — `drop`: он обратим сборкой; `remove` — только если человек сказал удалить и код.

## 2. Перед удалением

```bash
docker compose run --rm gen neral list                           # какие сценарии есть в scenarios/
docker compose run --rm gen neral remove <id>                    # без --yes: что будет удалено (файлов, каталог)
git -C . status --short scenarios/<id>/ && git log --oneline -3 -- scenarios/<id>/   # закоммичен ли код
```

Покажи человеку: id и адрес `/<slug>/`, способ, что пропадёт; для `remove` — есть ли незакоммиченные файлы
(они пропадут безвозвратно). Жди подтверждения.

## 3. Удаление

```bash
docker compose run --rm gen neral drop <id>            # снять с показа
docker compose run --rm gen neral remove <id> --yes    # целиком
```

Через ручку (токен — `NERAL_ADMIN_TOKEN` из `.env` сервера; если пуст, ручка выключена и отвечает 404):

```bash
curl -s -X DELETE -H "X-Admin-Token: $NERAL_ADMIN_TOKEN" http://<host>:8080/api/admin/scenarios/<id>
```

Токен не выводи в ответах и логах; не записывай его в файлы репозитория.

## 4. Проверка после

```bash
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc \
  "SELECT count(*) FROM pg_namespace WHERE nspname LIKE '"'"'<id>\_%'"'"'"'   # 0
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8080/api/<slug>/config   # 404
docker compose run --rm gen neral smoke --all          # остальные сценарии живы
```

Для `remove` закоммить удаление каталога (если он был в git) отдельным коммитом с причиной — в ветке
`chore/remove-<id>` от свежего `main`, не в `main` (`AGENTS.md`, «Ветки»); скриншоты-эталоны
и тесты сценария уходят вместе с каталогом. Если сценарий упоминался в документах (`README.md`, таблица
сценариев), убери упоминание в том же коммите.

## Отчёт человеку

Что удалено (id, способ), что осталось (код / ничего), результат проверок, как вернуть (`neral build <id>` для
`drop`; из git — для закоммиченного `remove`).
