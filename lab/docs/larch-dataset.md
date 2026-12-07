# Raw-набор Larch Valley (demo) для Lab — платформенная инструкция

Служебный документ платформы (задача #37, блок 1). В кандидатский комплект не входит:
выдача материалов задания — отдельный блок. Здесь: откуда берётся raw, как он попадает
в ClickHouse, что проверено и что нет.

## Источник и что не меняется

- Источник — существующий demo-сценарий `demo/scenarios/larch_valley` (модель курорта:
  календарь и погода, справочники, гости, визиты, продажи, сеансы, старты, брони,
  регистрации, членства, пробные занятия, отзывы, обращения, сделки, реклама, план).
  Генератор demo и `config.yaml` **не изменяются и не копируются**: Lab использует их
  как есть (`model.calibrate` → `model.checks`).
- Seed исходного набора — **42** (`config.yaml: seed`), период 2024-05-01…2026-06-14.
  Как и в `retail_small`, seed — механизм воспроизводимости, не скрытый набор.
- 23 raw-таблицы, имена и порядок колонок — те же, что в demo `sql/raw.sql`. Значения,
  NULL, даты и денежная точность не подгоняются: экспорт — перенос, а не пересчёт.

## Контракт raw для ClickHouse

demo грузит raw в PostgreSQL, Lab — в ClickHouse, поэтому нужен явный mapping типов
(`lab/gen/larch_valley.py`): `date` → `Date`, `numeric(P, S)` → `Decimal(P, S)`,
`boolean` → `Bool`, `text` → `String`, NULL-колонки → `Nullable(...)`,
`bigint/integer/smallint` → `Int64/Int32/Int16`. DDL — MergeTree с ключом сортировки по
первичному ключу справочника или дню/идентификатору факта. `demo/.../sql/raw.sql` не
изменяется: mapping — собственность Lab, источник имён и порядка колонок — контракт
(`COLUMN_TYPES` в `lab/gen/larch_valley.py`).

## Подготовка набора (стенд, зависимости demo)

Генерация требует pandas/numpy/PyYAML — это зависимости demo (`demo/requirements.txt`).
В образ загрузчика они **не** входят: там исполняется только чтение готового набора.

~~~bash
cd <копия платформы>
python3 -m pip install --no-cache-dir -r demo/requirements.txt   # на стенде, не локально
python3 lab/gen/larch_valley.py --seed 42 --out <STATE>/dataset-larch-valley
~~~

Запуск из узкого staging-каталога без `.git` (рецепт `lab/runtime/local-run.md`: в контейнер идёт
только allowlist исходников) требует явной ревизии: `--source-revision <git HEAD копии платформы>`.
Без неё (и без доступного git) подготовка останавливается — manifest с ревизией «unknown» не пишется.

Экспорт делает три вещи и падает, если что-то не так (молчаливой подгонки нет):

1. штатная калибровка `model.calibrate` (сюжетные дни, конфиг и seed — из demo);
2. `model.checks` исходной модели — провал любой проверки останавливает экспорт
   (список провалов в сообщении ошибки), набор с провалом не пишется;
3. запись CSV + `manifest.json` с provenance: `case`, `seed`, `generator_version`
   (ревизия demo), `source`, `source_revision` (git HEAD), `period`,
   `calibration_iterations` и множители калибровки, результаты `model_checks`,
   по каждой таблице — число строк, sha256 и колонки с типами.

Каталог набора — вне git, CSV и бинарники не коммитятся: воспроизводится командой выше.

## Загрузка в ClickHouse (штатная команда runtime)

Набор читает тот же загрузчик (`lab/gen/loader.py`), что и `retail_small`; контракт raw
выбирается по `manifest.case` (`retail_small` → `lab/gen/schema.py`,
`larch_valley` → `lab/gen/larch_valley.py`), неизвестный набор — явная ошибка.

~~~bash
lab/runtime/lab.sh start && lab/runtime/lab.sh health
lab/runtime/lab.sh reset-raw --yes --case larch_valley
lab/runtime/lab.sh sql "SELECT count() FROM larch_valley.fact_sale"
~~~

- `--case larch_valley` — база `larch_valley`, набор `<STATE>/dataset-larch-valley`
  (монтируется в контейнер как `/dataset:ro`). Без `--case` — прежний `retail_small`
  (база `retail`, `<STATE>/dataset`): raw одного набора не затирает другой.
- Порядок замены прежний: manifest → sha256/строки → проверки набора → CREATE TABLE →
  сверка существующей схемы (DESCRIBE) → TRUNCATE с проверкой пустости → INSERT
  типизированными значениями → сверка фактических счётчиков с manifest. Отказ на любом
  шаге — явная ошибка; несовпадение схемы существующей таблицы — отказ до разрушения.
- Образ загрузчика собирается из `lab/gen/` (`images/Dockerfile.loader`), поэтому после
  изменения контракта его нужно пересобрать рецептом стенда — новых пакетов в образе нет.

## Проверено / не проверено

Проверено локально (без docker/БД/сети): полный состав таблиц, колонок, типов и
грейна сверен с demo `sql/raw.sql`; `prepare` → `dataframe_records` проходит на
подменённых зависимостях demo (yaml/pandas/DataFrame-двойник) и выбирает колонки
модели строковыми именами; mapping типов и DDL, roundtrip
null/date/decimal/bool через CSV (`schema.format_value` → `schema.read_row`), проверки
набора по контракту, загрузка на fake-клиенте ClickHouse (`loader.load_dataset`),
выбор контракта по manifest, отказ на провале `model.checks`, выбор набора и базы в
`lab/runtime/lab.sh` (fake docker). Тесты — `lab/gen/test_larch_valley.py`,
`lab/runtime/test_runtime.py`.

**Не проверено:** живая генерация набора (на машине разработки нет зависимостей demo —
шаг 1 `pip install` на стенде) и живая загрузка в ClickHouse (нужен согласованный прогон
на стенде A2 после сборки образа). Живой прогон — отдельный согласованный блок вместе с
выдачей доступов и автодеплоем (#37, блок 2).
