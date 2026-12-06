# `lab/scripts` — доверенные команды `lab-ctl`

| Файл | Назначение |
| --- | --- |
| `gitea_api.py` | клиент admin API Gitea: head, статусы, создание/отзыв задания (C2) |
| `solution_snapshot.py` | подготовка снимка каталогов решения на точном SHA для доставки на ВМ задания (C1) |

## Снимок решения: `solution_snapshot.py`

~~~bash
python3 lab/scripts/solution_snapshot.py \
  --repo /var/lib/neral/mirror/retail-demo.git \
  --assignment-id retail-demo \
  --sha 2dc320d07d6c545895e0b70f68f2ea479d775859 \
  --output-parent ~/.local/state/neral/deploy
~~~

Результат — каталог `<output-parent>/<assignment_id>/<sha>/` с содержимым поддерживаемых путей
решения и `manifest.json`; в stdout печатается JSON `{"destination", "manifest", "reused"}`,
отказ — код 2 и сообщение в stderr без содержимого файлов и адресов.

- Вход — **локальный** bare/обычный Git mirror; получения mirror из Gitea и credentials здесь нет
  (следующий блок C1). SHA — полные 40 hex; ветка, тег, дерево или блоб отказом, объект должен быть
  `commit`.
- Доставляются только обычные файлы путей `airflow/dags/`, `dbt/`, `bi/`. Прочие файлы корня
  (`docker-compose.yml`, `Dockerfile`, `README.md`) не попадают. Внутри разрешённых каталогов
  symlink, gitlink/submodule и опасные/неоднозначные имена (управляющие символы, `.`/`..`, `.git`,
  регистровые коллизии) — отказ, а не пропуск. Строгий allowlist BI из `lab/runtime/lab.sh
  bi-deploy` (только `api/*.py`, `frontend/src`, `frontend/public`) применяется runtime-ом при
  деплое; подготовка его не ослабляет и не дублирует.
- Mirror недоверенный: дерево не checkout-ится, читаются только объекты (`ls-tree` +
  `cat-file --batch`), поэтому `.gitattributes`, фильтры, hooks и конфиг mirror не исполняются
  и не меняют байты. Git запускается без shell, с `GIT_CONFIG_NOSYSTEM`, пустым `GIT_CONFIG_GLOBAL`,
  `--no-replace-objects` и без унаследованного `GIT_DIR`.
- Права: каталоги 0700, файлы и `manifest.json` 0600. `output-parent` — существующий каталог вне
  репозитория, 0700, без записи группе/другим, не symlink. Подготовка идёт в staging внутри
  `<output-parent>/<assignment_id>/` и публикуется атомарным переименованием только после сверки
  всех путей, размеров и sha256; при отказе staging удаляется.
- Повтор того же задания/SHA безопасен: существующий снимок сверяется с содержимым и повторно
  используется (`"reused": true`). Повреждённый, дополненный или подменённый каталог, а также
  чужой destination не перезаписываются и не выдаются готовым — явный отказ.
- Лимиты: 2000 файлов, 1 МиБ на файл, 20 МиБ суммарно (те же значения, что у шаблона в
  `gitea_api.py`); список дерева читается с пределом 4 МиБ.
- Отсутствие `airflow/dags/`, `dbt/`, `bi/` — не ошибка: снимок может быть пустым. Предметные
  формулы, качество решения и обязательность компонентов подготовка не проверяет.
- Требуется системный `git`, сторонних пакетов нет. Тесты:
  `python3 -m unittest discover -s lab/scripts -p 'test_*.py'`.
