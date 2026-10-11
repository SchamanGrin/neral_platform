# stand-speed — актуальная практика

Собрано 2026-10-11 (веб-поиск, документация, PyPI JSON, GitHub API, `git help config` 2.43, код `neral-e2e`). Для спеки
`tasks/stand-speed/spec.md`. Доставка бандлом, `basetemp` на сессию, имена проектов compose, Docker Hub —
уже разобраны в `tasks/e2e-stand-a2/research.md` (Q1, Q13, Q15, Q16); здесь не повторяются.

## Вопросы
- Q1. Как доставлять инкремент на долгоживущую ВМ: бандл от прошлого SHA или `git push` по ssh?
- Q2. Как чистить окружение Docker между кругами, не теряя кэш сборки?
- Q3. Срок жизни долгоживущей ВМ: как зрелые системы гасят простаивающие среды (пульс, простой, предельный срок)?
- Q4. `pytest-xdist`: версия, лицензия, сопровождение, зависимости.
- Q5. Режимы распределения и число воркеров; что выбрать при модульных фикстурах и длинных тестах.
- Q6. Совместимость с нашими флагами: `-v -s`, `--junit-xml`, `--basetemp`, `-p no:cacheprovider`.
- Q7. Фикстуры `session`/`module` под xdist и изоляция ресурсов Docker (имена, порты, сети).
- Q8. Известные дефекты xdist, значимые для нас.
- Q9. Длинный хвост: сортировка по длительности, `pytest-split`, `pytest-randomly`.
- Q10. Сколько параллели даёт 4 vCPU для тестов, ждущих Docker; есть ли смысл `-n` больше ядер.

## Ответы

### Q1. Доставка инкремента
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Инкрементальный бандл `<прошлый SHA>..<ветка>`, `git bundle verify` перед `fetch`, откат на полный бандл | `e2e-stand-a2/research.md` Q1 ([git-bundle](https://git-scm.com/docs/git-bundle)) | механизм уже есть в `stand.sh`; нужна только память «прошлый SHA на ВМ» — читать его с ВМ (`git rev-parse`), а не хранить у разработчика |
| `receive.denyCurrentBranch=updateInstead` — push в выбранную ветку не-голого репозитория обновляет рабочее дерево; «удобно при разработке внутри ВМ»; отказ, если дерево или индекс грязные; настраивается хуком `push-to-checkout` | `git help config`, git 2.43 (локально) | альтернатива бандлу: `git push ssh://vm/...` сам договаривается о недостающих объектах, без учёта «прошлого SHA». Но меняет схему доставки, ради которой ресерч e2e-stand-a2 выбрал бандл |

### Q2. Чистка Docker между кругами
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `compose down` без `-v` тома не удаляет; `-v` — именованные тома из `volumes:` и анонимные; внешние тома и сети не удаляются никогда; `--remove-orphans` — контейнеры служб вне файла | [compose down](https://docs.docker.com/reference/cli/docker/compose/down/) (2026-10) | тесты сами делают `down`; уборка круга — страховка от упавших тестов |
| `docker system prune`: остановленные контейнеры, неиспользуемые сети, висячие образы, **кэш сборки**; тома — только с `--volumes`; `--filter until=` | [Pruning](https://docs.docker.com/engine/manage-resources/pruning/) (2026-10) | `system prune` между кругами **нельзя** — снесёт кэш сборки и сведёт выигрыш I6 к нулю |
| `docker volume prune` по умолчанию — только анонимные; `--all` (API 1.42+) — и именованные; фильтр только `label` / `label!=` | [volume prune](https://docs.docker.com/reference/cli/docker/volume/prune/) (2026-10) | уборка: `docker rm -f` контейнеров по префиксам `e2e-*` / метке, `docker network prune -f`, `docker volume prune -af --filter label!=<keep>`; кэш pip `neral-reports-pip` пометить меткой keep |
| GC BuildKit периодический: для драйвера `docker` — `builder.gc` в `daemon.json`, `defaultKeepStorage` (в Desktop 20 ГБ), правила: исходники/кэш-mount старше 48 ч, кэш старше 60 дней, сверх лимита | [Build GC](https://docs.docker.com/build/cache/garbage-collection/) (2026-10) | на ВМ живущей часы кэш сборки переживает круги сам; лимит задать по диску ВМ, чтобы диск не кончился |
| Каждый проект compose создаёт свою сеть; при ~30 одновременно живых сетях — `could not find an available, non-overlapping IPv4 address pool`; лечится `network prune` или `default-address-pools` в `daemon.json` | [Docker forum](https://forums.docker.com/t/error-could-not-find-an-available-non-overlapping-ipv4-address-pool-among-the-defaults-to-assign-to-the-network/139459/2), [phpdeveloper](https://phpdeveloper.org.uk/?p=4781); формат — [dockerd](https://docs.docker.com/reference/cli/dockerd/) | точное число в официальных документах не найдено. Риск двояк: сироты-сети копятся между кругами; под xdist живых сетей вдвое-вчетверо больше |

### Q3. Срок жизни долгоживущей среды
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Codespaces: простой по умолчанию 30 мин (5–240), предельный срок 12 ч; активность — ввод и вывод терминала; по простою — остановка | [GitHub Docs](https://docs.github.com/en/codespaces/setting-your-user-preferences/setting-your-timeout-period-for-github-codespaces) (2026-10) | образец: два предела — простой и абсолютный срок |
| Coder: autostop с «activity bump» — срок сдвигается, пока есть сессии (SSH и др.); отдельно — удаление заброшенных сред | [Coder scheduling](https://coder.com/docs/user-guides/workspace-scheduling) (2026-10) | пульс = каждая команда `stand.sh` к ВМ продлевает срок; абсолютный предел сверху |
| Самоуничтожение изнутри ВМ — не делать (ключ с правом удаления на ВМ); метка срока — в имени/метаданных ВМ, уборщик на стороне разработчика | `e2e-stand-a2/research.md` Q14 | срок храним в метаданных ВМ (как сейчас `--ttl`), продление — переписать дедлайн при каждом круге |

### Q4. `pytest-xdist`
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| 3.8.0 (2025-06-30), MIT, Python ≥ 3.9, зависимости `execnet>=2.1` (2.1.2, 2025-11, MIT), `pytest>=7`; `psutil` — опция для `-n logical` | [PyPI JSON](https://pypi.org/pypi/pytest-xdist/json), [changelog](https://pytest-xdist.readthedocs.io/en/stable/changelog.html) | два пакета колёсами, без сборки — подходит медленной сети; `psutil` не нужен |
| Сопровождается: последний коммит 2026-10-07, 310 открытых задач; pytest — 9.1.1 (2026-06-19) | GitHub API, PyPI (2026-10-11) | живой проект pytest-dev; версии закрепить (`pytest-xdist==3.8.0`) |

### Q5. Режимы и число воркеров
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `load` — любой свободный воркер; `loadscope` — модуль/класс целиком на один воркер, крупные группы первыми (3.5.0); `loadfile` — файл целиком; `loadgroup` — по `xdist_group`, прочее как `load`; `worksteal` — ровный делёж + кража из чужих очередей, «лучше при сильно разной длительности» | [distribution](https://pytest-xdist.readthedocs.io/en/stable/distribution.html) (3.8.0) | см. В3 |
| `-n auto` = физические ядра; `-n logical` = логические (нужен `psutil`, иначе как `auto`); `PYTEST_XDIST_AUTO_NUM_WORKERS` и хук переопределяют `auto`; `--maxprocesses` ограничивает | там же | на ВМ виртуальные ядра — `auto` даёт 4 (по числу vCPU, гипотеза: зависит от топологии гостя); число задавать явно `-n <N>` |

### Q6. Совместимость с нашими флагами
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `-s` под xdist **не работает**: execnet не передаёт stdout/stderr воркеров; планов нет. `--pdb` отключён | [Known limitations](https://pytest-xdist.readthedocs.io/en/stable/known-limitations.html) (3.8.0) | шаги `step(...)` из `-s` в журнал прогона перестанут идти потоком → вывод шагов писать в файл на воркер (`PYTEST_XDIST_WORKER` → `log-gw<N>`, как в how-to) или через `logging` |
| Лог на воркер — рецепт в документации (`pytest_configure` + `PYTEST_XDIST_WORKER`) | [how-to](https://pytest-xdist.readthedocs.io/en/stable/how-to.html) | заменяет `-s` для разбора падений |
| `--junit-xml` под xdist собирается контроллером; исторический дефект (перепутанные отчёты, pytest 2.8) исправлен; открытых задач про junitxml, кроме `--looponfail` (#88), нет | pytest changelog (через поиск), GitHub search (2026-10-11) | один XML на сессию сохраняется; захваченный вывод попадёт в `system-out` (без `-s`) — проверить на прогоне |
| `basetemp` воркерам настраивается автоматически, всё — под одним каталогом прогона; `--basetemp` чистится «вслепую» | [tmp_path](https://docs.pytest.org/en/stable/how-to/tmp_path.html) (pytest 9.x) | `--basetemp=$RUN/tmp/<сессия>` оставить как есть |
| Порядок и число собранных тестов должны совпадать на всех воркерах (параметры из `set` — ошибка) | Known limitations | проверить `parametrize` в `reports`-тестах |

### Q7. Фикстуры и изоляция ресурсов
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `session`-фикстура выполняется в **каждом** воркере; «один раз на прогон» — через `FileLock` в `tmp_path_factory.getbasetemp().parent` | [how-to](https://pytest-xdist.readthedocs.io/en/stable/how-to.html) (3.8.0) | `pg` (`session`) в `report-engine` и `reports-service` поднимется N раз — дёшево и изолированно (имя `e2e-reports-pg-<uuid>`, порт от ядра); FileLock не нужен |
| `worker_id` (`gw0`…, без xdist — `master`), `PYTEST_XDIST_WORKER`, `PYTEST_XDIST_WORKER_COUNT`, `testrun_uid` | там же | имена ресурсов уже уникальны по uuid — добавлять `worker_id` не обязательно; полезно в именах логов |
| Код: `deployed` в `service-contract` — `scope="module"`, поднимает площадку и выкатку; под `load` тесты модуля разойдутся по воркерам и каждый поднимет свою | `e2e/tests/reports/service-contract/conftest.py` | требует `loadscope`/`loadfile`, иначе параллель **удлинит** прогон |
| Код: `free_port()` через `bind(0)` в `rs_kit`/`rs_stand` — гонка «узнал → занял» между процессами | `e2e-stand-a2/research.md` Q16 | под xdist гонка из редкой станет регулярной; лучше порт от ядра (`127.0.0.1::<порт>`) или повтор при `address in use` |

### Q8. Известные дефекты xdist
| Что есть | Источник | Для нас |
| --- | --- | --- |
| #1378 (открыт, 2026-09): при падении воркера в `loadscope`/`loadgroup` завершённые группы ставятся в очередь пустыми — зависание в конце прогона (3.8.0, pytest 9.0.3) | [issue #1378](https://github.com/pytest-dev/pytest-xdist/issues/1378) | у нас воркер может упасть по OOM; нужен внешний таймаут сессии (`timeout` в `remote.sh`) |
| #1386 (закрыт в master 2026-10-07, не выпущен): на pytest `main` `loadgroup` молча перестаёт группировать | [issue #1386](https://github.com/pytest-dev/pytest-xdist/issues/1386) | не использовать `loadgroup` либо закрепить пару pytest/xdist |
| #1196 (открыт): `Unexpectedly no active workers available` на успешном прогоне | [issue #1196](https://github.com/pytest-dev/pytest-xdist/issues/1196) | редкое; итог брать по XML, не только по коду выхода |

### Q9. Длинный хвост
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `--durations=N --durations-min=S` — самые долгие тесты | [pytest usage](https://docs.pytest.org/en/stable/how-to/usage.html) (9.x) | добавить в каждую сессию: данные для балансировки и порога |
| xdist сам по длительности не сортирует; `pytest-slow-first` 1.0.3 (2024-01, MIT) сортирует по прошлому прогону | [PyPI](https://pypi.org/project/pytest-slow-first/), [GitHub](https://github.com/joaovitorsilvestre/pytest-slow-first) | не брать: слабое сопровождение; `loadscope` 3.5+ уже ставит крупные группы первыми |
| `pytest-split` 0.11.0 (2026-02-03, MIT) — делит набор на N частей по файлу длительностей (`--splits/--group`), для параллели **между машинами/заданиями CI** | [PyPI](https://pypi.org/pypi/pytest-split/json) | не нужен: у нас одна ВМ |
| `pytest-randomly` 5.0.0 (2026-09-01, MIT) — случайный порядок и сид; совместим с xdist | [PyPI](https://pypi.org/pypi/pytest-randomly/json) | ускорения не даёт; не брать в задачу |

### Q10. 4 vCPU и тесты, ждущие Docker
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Официальных рекомендаций «`-n` больше ядер для I/O-тестов» нет; xdist не ограничивает `-n` числом ядер; рекомендуемый путь — замер | [distribution](https://pytest-xdist.readthedocs.io/en/stable/distribution.html), поиск 2026-10-11 | число воркеров — по замеру на A2, не по формуле |
| Замер прогона 3: 4 vCPU загружены на ~1,4, память 1,8 ГБ из 16 при последовательном прогоне | `docs/backlog-infra.md` I5 | на 1 тест ≈0,35 ядра → 4 воркера ≈1,4×(до 4) — упрётся в CPU при сборках; память при 8 ГБ — оценить по пику |

## Выводы для спеки
- **В1 — между кругами чистить точечно, кэш сборки не трогать.** Уборка круга: контейнеры по префиксу/метке тестов,
  `docker network prune -f`, `docker volume prune -af --filter label!=keep`; **не** `docker system prune` и не
  `builder prune`. GC сборки — лимитом `builder.gc.defaultKeepStorage` в `daemon.json` по диску ВМ. → Требование
  `stand.sh test` (шаг уборки), риск «кончились адреса сетей». → [Pruning](https://docs.docker.com/engine/manage-resources/pruning/),
  [volume prune](https://docs.docker.com/reference/cli/docker/volume/prune/), [Build GC](https://docs.docker.com/build/cache/garbage-collection/).
- **В2 — срок ВМ отладки: простой + абсолютный предел, как Codespaces/Coder.** Каждая команда `stand.sh` к ВМ
  продлевает дедлайн (пульс); абсолютный предел сверху (например, 4 ч); уборщик и удаление — на стороне
  разработчика, ключ облака на ВМ не кладём. → Порог в спеке, команды `up/test/down`.
  → [Codespaces](https://docs.github.com/en/codespaces/setting-your-user-preferences/setting-your-timeout-period-for-github-codespaces), [Coder](https://coder.com/docs/user-guides/workspace-scheduling).
- **В3 — `pytest-xdist==3.8.0`, режим `--dist loadscope`, `-n` явным числом.** `load`/`worksteal` раздробят модульную
  фикстуру `deployed` (`service-contract`) по воркерам — каждая поднимет свою площадку; `loadscope` держит модуль
  на одном воркере и с 3.5 раздаёт крупные модули первыми. `loadgroup` — не брать (#1386). Зависимость: MIT,
  колёса, `execnet` — второй пакет. → Решение в спеке. → [distribution](https://pytest-xdist.readthedocs.io/en/stable/distribution.html), [changelog](https://pytest-xdist.readthedocs.io/en/stable/changelog.html).
- **В4 — `-s` под xdist не работает: потоковые шаги — в файл на воркер.** Журнал шагов (`step`) писать в
  `logs/<сессия>-<worker_id>.log` (через `PYTEST_XDIST_WORKER`), `--junit-xml` остаётся одним файлом на сессию;
  `--durations=20` — в каждой сессии. Это меняет разбор падений в `runs/<n>.md`. → [Known limitations](https://pytest-xdist.readthedocs.io/en/stable/known-limitations.html), [how-to](https://pytest-xdist.readthedocs.io/en/stable/how-to.html).
- **В5 — изоляция ресурсов: имена уже уникальны (uuid), слабое место — `free_port()` и сети.** Заменить
  `bind(0)`-порты на порты от ядра или повтор при занятом порту; следить за числом живых сетей compose
  (при необходимости `default-address-pools`). `session`-фикстуры `pg` в каждом воркере допустимы, FileLock не нужен.
  → [how-to](https://pytest-xdist.readthedocs.io/en/stable/how-to.html), `e2e-stand-a2/research.md` Q16.
- **В6 — внешний таймаут на сессию pytest.** При падении воркера (OOM) `loadscope` может зависнуть до конца
  (#1378, открыт): сессию ограничивать `timeout` в `remote.sh`, итог — по XML. → [#1378](https://github.com/pytest-dev/pytest-xdist/issues/1378).
- **В7 — число воркеров — по замеру, не по ядрам.** Документа о «`-n` больше ядер для I/O» нет; при загрузке
  ~0,35 ядра на тест начать с `-n 4`, замерить 4 и 6 на 4/8; порог ≤ 15 мин проверять тремя прогонами.
  `pytest-split`, `pytest-randomly`, `pytest-slow-first` в задачу не брать. → [pytest-split](https://pypi.org/pypi/pytest-split/json), [pytest-randomly](https://pypi.org/pypi/pytest-randomly/json).
- **В8 — доставка инкремента: оставить бандл, «прошлый SHA» читать с ВМ.** `git push` с `updateInstead` проще по
  учёту, но меняет утверждённую схему доставки (I4 — доставка из GitHub — вне задачи). → `git help config` 2.43,
  `e2e-stand-a2/research.md` Q1.

## Не подтверждено
- Точный предел числа сетей Docker по умолчанию (~30–31) — только форумы; официального числа нет.
- Что `-n auto` на ВМ A2 даст 4: зависит от того, как гость видит топологию vCPU (ядра против потоков) — проверить `nproc`/`lscpu` на ВМ.
- Пик памяти при 4–6 воркерах на 8 ГБ: fakehost (dind, `--privileged`) с выкаткой — самый тяжёлый; оценки нет, нужен замер.
- Сохраняется ли захваченный вывод в `system-out` junit под xdist в pytest 9.1 — по истории исправлено, свежего подтверждения нет.
- Поведение параллельных `docker build` одного тега на одном демоне (дедупликация BuildKit) — источника не нашли; гипотеза: сборка образов — до pytest, один раз.

## Источники
- [pytest-xdist: distribution](https://pytest-xdist.readthedocs.io/en/stable/distribution.html) — 2026-10-11
- [pytest-xdist: how-to](https://pytest-xdist.readthedocs.io/en/stable/how-to.html) — 2026-10-11
- [pytest-xdist: known limitations](https://pytest-xdist.readthedocs.io/en/stable/known-limitations.html) — 2026-10-11
- [pytest-xdist: changelog](https://pytest-xdist.readthedocs.io/en/stable/changelog.html) — 2026-10-11
- [PyPI pytest-xdist](https://pypi.org/pypi/pytest-xdist/json), [pytest](https://pypi.org/pypi/pytest/json), [pytest-split](https://pypi.org/pypi/pytest-split/json), [pytest-randomly](https://pypi.org/pypi/pytest-randomly/json), [pytest-slow-first](https://pypi.org/project/pytest-slow-first/) — 2026-10-11
- [xdist #1378](https://github.com/pytest-dev/pytest-xdist/issues/1378), [#1386](https://github.com/pytest-dev/pytest-xdist/issues/1386), [#1196](https://github.com/pytest-dev/pytest-xdist/issues/1196) — 2026-10-11
- [pytest: tmp_path](https://docs.pytest.org/en/stable/how-to/tmp_path.html), [pytest: usage](https://docs.pytest.org/en/stable/how-to/usage.html) — 2026-10-11
- [docker compose down](https://docs.docker.com/reference/cli/docker/compose/down/), [Pruning](https://docs.docker.com/engine/manage-resources/pruning/), [volume prune](https://docs.docker.com/reference/cli/docker/volume/prune/), [Build GC](https://docs.docker.com/build/cache/garbage-collection/), [dockerd](https://docs.docker.com/reference/cli/dockerd/) — 2026-10-11
- [Docker forum: address pool](https://forums.docker.com/t/error-could-not-find-an-available-non-overlapping-ipv4-address-pool-among-the-defaults-to-assign-to-the-network/139459/2), [phpdeveloper: 31 networks](https://phpdeveloper.org.uk/?p=4781) — 2026-10-11
- [GitHub Codespaces: timeout](https://docs.github.com/en/codespaces/setting-your-user-preferences/setting-your-timeout-period-for-github-codespaces), [Coder: scheduling](https://coder.com/docs/user-guides/workspace-scheduling) — 2026-10-11
- `git help config` (`receive.denyCurrentBranch`), git 2.43.0 — 2026-10-11
