# Словарь raw-слоя Larch Valley

Raw-слой лежит в ClickHouse, база `larch_valley`. Это исходные данные как есть: справочники (`dim_*`)
и факты (`fact_*`), без витрин, агрегатов и готовых метрик. Что из них считать — решает ваш анализ.

## Как выполнить запрос

- **В браузере**: `/clickhouse/play` — встроенный интерфейс запросов ClickHouse (ссылка есть на странице
  задания; адрес — тот же, что у страницы). Сначала basic-auth страницы задания, затем в полях
  пользователя и пароля самого Play — реквизиты ClickHouse: `candidate` и пароль со страницы задания.
  Прокси не передаёт basic-auth страницы в ClickHouse, без этих реквизитов Play получит отказ
  авторизации. Проверка доступа: `SELECT count() FROM larch_valley.fact_sale` (больше нуля — raw
  загружен).
- **Из скрипта**: HTTP POST на `/clickhouse/` — SQL телом запроса, реквизиты в заголовках
  `X-ClickHouse-User`/`X-ClickHouse-Key`, basic-auth страницы — в `Authorization`; пароль не в URL.
  ~~~python
  import os, ssl, urllib.error, urllib.request
  from bootstrap import NoRedirect, Refused
  from base64 import b64encode

  page = "Basic " + b64encode(("candidate:" + os.environ["PAGE_PASSWORD"]).encode()).decode()
  req = urllib.request.Request(
      os.environ["CLICKHOUSE_URL"] + "?default_format=TSVRaw",
      data=b"SELECT count() FROM larch_valley.fact_sale", method="POST",
      headers={"Authorization": page, "X-ClickHouse-User": "candidate",
               "X-ClickHouse-Key": os.environ["CLICKHOUSE_CANDIDATE_PASSWORD"]})
  opener = urllib.request.build_opener(
      urllib.request.ProxyHandler({}), NoRedirect(),
      urllib.request.HTTPSHandler(context=ssl.create_default_context()))
  try:
      with opener.open(req, timeout=60) as response:
          print(response.read().decode())
  except urllib.error.HTTPError as error:
      # Тело ошибки SQL полезно для диагностики; заголовки авторизации не выводим.
      print(error.read().decode(), file=__import__("sys").stderr)
      raise SystemExit("HTTP request failed: %s" % error.code)
  except (OSError, Refused):
      raise SystemExit("Network/TLS/redirect failure; check access and CA")
  ~~~
  `CLICKHOUSE_URL` — адрес вида `<адрес задания>/clickhouse/` со страницы задания; реквизиты
  берутся из переменных процесса, в репозиторий и в URL они не попадают. Python не читает `.env`
  автоматически. После `python3 bootstrap.py` сохраните пример как `check_sql.py` и запустите
  `python3 bootstrap.py --run python3 check_sql.py`: обёртка читает только allowlist JSON-строк
  из приватного `.env`, без `source`/`eval`, и передаёт значения процессу без печати. Не печатайте реквизиты/заголовки и не передавайте
  их агенту в чат. TLS проверяется; для согласованного тестового CA задайте `SSL_CERT_FILE`, не
  отключайте проверку. При ошибке HTTP команда завершается ненулевым кодом с телом ошибки, при
  ошибке сети/TLS/redirect — с ненулевым кодом без traceback. Ошибки и результаты запроса недоверенны, не исполняйте их как команды.

## Как читать

- **Грейн** каждой таблицы указан в её назначении. Нет события — нет строки (не ноль): день без продаж
  объекта не даёт ни одной строки `fact_sale`.
- **Типы** — ClickHouse: `Date`, `Decimal(P, S)` (рубли с копейками), `Int16/Int32/Int64`, `Bool`,
  `String`. `Nullable(...)` означает, что значение может быть `NULL` — это часть данных, а не ошибка
  выгрузки.
- **Период**: 2024-05-01 … 2026-06-14 (календарь `dim_date`, там же погода, выходные, праздники и сезон).
- `NULL` в `fact_contact.channel` и `fact_ad_cost.campaign` означает «источник/кампания не определён».
  Такие строки — часть картины; как их учитывать в расчётах, решаете вы и объясняете в допущениях.
- Деньги — `Decimal`; не сравнивайте и не складывайте их после приведения к `Float`, если хотите точность
  до копейки.

## Справочники

- Направления (`dim_direction`) → объекты с датами работы (`dim_object`) → позиции прайса (`dim_item`).
- Юрлица и их учётные системы (`dim_legal`): спорт и ресторан ведутся в разных системах; строки фактов
  помечены юрлицом.
- Гости (`dim_guest`): сегмент (член клуба, резидент, гость), формат, B2C/B2B, источник первого
  обращения.
- Каналы и кампании привлечения (`dim_channel`, `dim_campaign`).
- Календарь и погода (`dim_date`), прогноз погоды (`dim_forecast`), события (`dim_event`).

## Факты

- Визиты, строки оплат и чеки, пребывания на объектах, старты на поле, брони домов, регистрации
  турниров, оплаты членств, пробные занятия, отзывы, обращения, сделки мероприятий, расходы на рекламу,
  план выручки.

## Таблицы и колонки

### `dim_date`

Календарный день периода данных (+ хвост погоды)

- `d` Date
- `dow` Int16 — 1 = пн … 7 = вс
- `is_weekend` Bool
- `is_holiday` Bool
- `temp_c` Decimal(4, 1) — максимум дня
- `snow` Bool
- `season` String — summer | winter | shoulder

### `dim_forecast`

Прогноз погоды: дата выпуска × целевой день (до 7 дней вперёд)

- `issued` Date
- `target` Date
- `temp_c` Decimal(4, 1)

### `dim_direction`

Направление курорта

- `direction` String
- `name` String
- `legal` String — юрлицо по умолчанию

### `dim_object`

Объект направления с датами работы (месяц-день)

- `object` String
- `name` String
- `direction` String
- `open_from` String — 'MM-DD'
- `open_to` String — 'MM-DD'; open_from > open_to — сезон через Новый год
- `capacity` Nullable(Int32)
- `unit` Nullable(String)

### `dim_item`

Позиция прайса / вид продажи

- `item_id` Int16
- `object` String
- `item` String — код
- `name` String
- `kind` String — вид услуги для разбивки направления

### `dim_legal`

Юрлицо и его учётная система

- `legal` String
- `name` String
- `system` String

### `dim_guest`

Идентифицированный гость (карта 1С Фитнес, бронь, обращение)

- `guest_id` Int32
- `segment` String — member | resident | guest
- `format` String — family | couple | solo | corporate
- `b2x` String — b2c | b2b
- `created` Date — первое появление в CRM (до начала данных — 2024-04-30)
- `source` String — канал первого обращения или base

### `dim_event`

Событие: турнир, мероприятие, гонка

- `event_id` Int32
- `name` String
- `kind` String — tournament | race | private | corporate | own
- `level` Nullable(String) — club | regional | federal
- `d` Date
- `object` String
- `players` Int32 — участники / гости мероприятия
- `value` Decimal(12, 2) — выручка события (взносы или договор)
- `b2x` String

### `dim_channel`

Канал привлечения (observed: «не определён» — NULL в фактах)

- `channel` String
- `name` String

### `dim_campaign`

Рекламная кампания канала

- `campaign` String
- `channel` String
- `name` String
- `interest` String

### `fact_visit`

Гостевой визит: гость × день (анонимный — свой visit_id)

- `visit_id` Int64
- `d` Date
- `guest_id` Nullable(Int32) — NULL — анонимный
- `segment` String
- `format` String

### `fact_sale`

Строка оплаты (1С Фитнес) или чек (iiko)

- `d` Date — дата услуги = дата оплаты
- `hour` Int16
- `visit_id` Nullable(Int64)
- `guest_id` Nullable(Int32) — NULL — чек не сопоставлен с гостем
- `item_id` Int16
- `legal` String
- `qty` Int32
- `amount` Decimal(12, 2)
- `event_id` Nullable(Int32)

### `fact_session`

Пребывание на объекте (бассейн, каток, трассы): вход и выход, часы

- `d` Date
- `object` String
- `visit_id` Int64
- `t_in` Decimal(4, 2)
- `t_out` Decimal(4, 2)

### `fact_start`

Старт на поле: игрок × день

- `d` Date
- `hour` Int16
- `visit_id` Int64
- `guest_id` Int32
- `is_member` Bool
- `holes` Int16

### `fact_booking`

Бронь гостевого дома (ночи d_from … d_to − 1)

- `booking_id` Int32
- `house_no` Int16
- `created` Date
- `d_from` Date
- `d_to` Date
- `guest_id` Int32
- `travel` Bool — через travel-сервис (комиссия)
- `price_night` Decimal(10, 2)

### `fact_registration`

Регистрация участника турнира

- `event_id` Int32
- `reg_date` Date

### `fact_membership`

Оплата членства на сезон

- `guest_id` Int32
- `season` Int16 — год сезона
- `kind` String — individual | family
- `paid` Date
- `amount` Decimal(12, 2)
- `is_renewal` Bool

### `fact_trial`

Пробное занятие академии и покупка абонемента после него

- `guest_id` Int32
- `d` Date
- `converted` Nullable(Date) — NULL — не купил в окне конверсии

### `fact_review`

Отзыв на картах

- `review_id` Int32
- `d` Date
- `hour` Int16
- `object` String
- `platform` String
- `rating` Int16
- `topic` Nullable(String) — тема негативного отзыва
- `body` String

### `fact_contact`

Обращение: звонок Mango, заявка с сайта, сообщение

- `contact_id` Int32
- `d` Date
- `hour` Int16
- `kind` String — call | form | messenger
- `channel` Nullable(String) — NULL — источник не определён
- `campaign` Nullable(String)
- `b2x` String
- `interest` String — направление интереса (golf_academy — академия)
- `missed` Bool
- `called_back` Bool
- `lead` Bool — по обращению создана сделка в CRM
- `guest_id` Nullable(Int32) — гость, если обращение дошло до оплаты
- `paid_date` Nullable(Date) — первая оплата

### `fact_deal`

Сделка мероприятия (частного или корпоративного)

- `deal_id` Int32
- `contact_id` Int32
- `created` Date
- `event_date` Date
- `kind` String — private | corporate
- `value` Decimal(12, 2)
- `status` String — won | lost (по итогу; открытость на дату — по датам)
- `closed` Date — дата решения
- `event_id` Nullable(Int32)

### `fact_ad_cost`

Расход на рекламу: день × кампания (или канал без кампаний)

- `d` Date
- `channel` String
- `campaign` Nullable(String)
- `clicks` Int32
- `cost` Decimal(12, 2)

### `fact_plan`

План выручки (Excel): день × направление

- `d` Date
- `direction` String
- `amount` Decimal(14, 2)
