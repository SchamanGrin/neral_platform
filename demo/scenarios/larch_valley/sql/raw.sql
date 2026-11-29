-- Сырой слой Larch Valley. {schema} — staging-схема сырых данных (платформа подменит её на рабочую после проверок).
-- Грейн каждой таблицы — в комментарии. Нет события — нет строки (не ноль): день без продаж объекта — ни одной
-- строки fact_sale. Ключи и индексы создаются после загрузки (hooks.generate).

CREATE SCHEMA {schema};

CREATE TABLE {schema}.dim_date (              -- календарный день периода данных (+ хвост погоды)
    d          date PRIMARY KEY,
    dow        smallint NOT NULL,             -- 1 = пн … 7 = вс
    is_weekend boolean NOT NULL,
    is_holiday boolean NOT NULL,
    temp_c     numeric(4, 1) NOT NULL,        -- максимум дня
    snow       boolean NOT NULL,
    season     text NOT NULL                  -- summer | winter | shoulder
);

CREATE TABLE {schema}.dim_forecast (          -- прогноз погоды: дата выпуска × целевой день (до 7 дней вперёд)
    issued  date NOT NULL,
    target  date NOT NULL,
    temp_c  numeric(4, 1) NOT NULL
);

CREATE TABLE {schema}.dim_direction (         -- направление курорта
    direction text PRIMARY KEY,
    name      text NOT NULL,
    legal     text NOT NULL                   -- юрлицо по умолчанию
);

CREATE TABLE {schema}.dim_object (            -- объект направления с датами работы (месяц-день)
    object     text PRIMARY KEY,
    name       text NOT NULL,
    direction  text NOT NULL,
    open_from  text NOT NULL,                 -- 'MM-DD'
    open_to    text NOT NULL,                 -- 'MM-DD'; open_from > open_to — сезон через Новый год
    capacity   integer,
    unit       text
);

CREATE TABLE {schema}.dim_item (              -- позиция прайса / вид продажи
    item_id  smallint PRIMARY KEY,
    object   text NOT NULL,
    item     text NOT NULL,                   -- код
    name     text NOT NULL,
    kind     text NOT NULL                    -- вид услуги для разбивки направления
);

CREATE TABLE {schema}.dim_legal (             -- юрлицо и его учётная система
    legal  text PRIMARY KEY,
    name   text NOT NULL,
    system text NOT NULL
);

CREATE TABLE {schema}.dim_guest (             -- идентифицированный гость (карта 1С Фитнес, бронь, обращение)
    guest_id integer PRIMARY KEY,
    segment  text NOT NULL,                   -- member | resident | guest
    format   text NOT NULL,                   -- family | couple | solo | corporate
    b2x      text NOT NULL,                   -- b2c | b2b
    created  date NOT NULL,                   -- первое появление в CRM (до начала данных — 2024-04-30)
    source   text NOT NULL                    -- канал первого обращения или base
);

CREATE TABLE {schema}.dim_event (             -- событие: турнир, мероприятие, гонка
    event_id  integer PRIMARY KEY,
    name      text NOT NULL,
    kind      text NOT NULL,                  -- tournament | race | private | corporate | own
    level     text,                           -- club | regional | federal
    d         date NOT NULL,
    object    text NOT NULL,
    players   integer NOT NULL,               -- участники / гости мероприятия
    value     numeric(12, 2) NOT NULL,        -- выручка события (взносы или договор)
    b2x       text NOT NULL
);

CREATE TABLE {schema}.dim_channel (           -- канал привлечения (observed: «не определён» — NULL в фактах)
    channel text PRIMARY KEY,
    name    text NOT NULL
);

CREATE TABLE {schema}.dim_campaign (          -- рекламная кампания канала
    campaign text PRIMARY KEY,
    channel  text NOT NULL,
    name     text NOT NULL,
    interest text NOT NULL
);

CREATE TABLE {schema}.fact_visit (            -- гостевой визит: гость × день (анонимный — свой visit_id)
    visit_id bigint NOT NULL,
    d        date NOT NULL,
    guest_id integer,                         -- NULL — анонимный
    segment  text NOT NULL,
    format   text NOT NULL
);

CREATE TABLE {schema}.fact_sale (             -- строка оплаты (1С Фитнес) или чек (iiko)
    d        date NOT NULL,                   -- дата услуги = дата оплаты
    hour     smallint NOT NULL,
    visit_id bigint,
    guest_id integer,                         -- NULL — чек не сопоставлен с гостем
    item_id  smallint NOT NULL,
    legal    text NOT NULL,
    qty      integer NOT NULL,
    amount   numeric(12, 2) NOT NULL,
    event_id integer
);

CREATE TABLE {schema}.fact_session (          -- пребывание на объекте (бассейн, каток, трассы): вход и выход, часы
    d        date NOT NULL,
    object   text NOT NULL,
    visit_id bigint NOT NULL,
    t_in     numeric(4, 2) NOT NULL,
    t_out    numeric(4, 2) NOT NULL
);

CREATE TABLE {schema}.fact_start (            -- старт на поле: игрок × день
    d         date NOT NULL,
    hour      smallint NOT NULL,
    visit_id  bigint NOT NULL,
    guest_id  integer NOT NULL,
    is_member boolean NOT NULL,
    holes     smallint NOT NULL
);

CREATE TABLE {schema}.fact_booking (          -- бронь гостевого дома (ночи d_from … d_to − 1)
    booking_id integer NOT NULL,
    house_no   smallint NOT NULL,
    created    date NOT NULL,
    d_from     date NOT NULL,
    d_to       date NOT NULL,
    guest_id   integer NOT NULL,
    travel     boolean NOT NULL,              -- через travel-сервис (комиссия)
    price_night numeric(10, 2) NOT NULL
);

CREATE TABLE {schema}.fact_registration (     -- регистрация участника турнира
    event_id integer NOT NULL,
    reg_date date NOT NULL
);

CREATE TABLE {schema}.fact_membership (       -- оплата членства на сезон
    guest_id   integer NOT NULL,
    season     smallint NOT NULL,             -- год сезона
    kind       text NOT NULL,                 -- individual | family
    paid       date NOT NULL,
    amount     numeric(12, 2) NOT NULL,
    is_renewal boolean NOT NULL
);

CREATE TABLE {schema}.fact_trial (            -- пробное занятие академии и покупка абонемента после него
    guest_id  integer NOT NULL,
    d         date NOT NULL,
    converted date                            -- NULL — не купил в окне конверсии
);

CREATE TABLE {schema}.fact_review (           -- отзыв на картах
    review_id integer NOT NULL,
    d         date NOT NULL,
    hour      smallint NOT NULL,
    object    text NOT NULL,
    platform  text NOT NULL,
    rating    smallint NOT NULL,
    topic     text,                           -- тема негативного отзыва
    body      text NOT NULL
);

CREATE TABLE {schema}.fact_contact (          -- обращение: звонок Mango, заявка с сайта, сообщение
    contact_id  integer NOT NULL,
    d           date NOT NULL,
    hour        smallint NOT NULL,
    kind        text NOT NULL,                -- call | form | messenger
    channel     text,                         -- NULL — источник не определён
    campaign    text,
    b2x         text NOT NULL,
    interest    text NOT NULL,                -- направление интереса (golf_academy — академия)
    missed      boolean NOT NULL,
    called_back boolean NOT NULL,
    lead        boolean NOT NULL,             -- по обращению создана сделка в CRM
    guest_id    integer,                      -- гость, если обращение дошло до оплаты
    paid_date   date                          -- первая оплата
);

CREATE TABLE {schema}.fact_deal (             -- сделка мероприятия (частного или корпоративного)
    deal_id    integer NOT NULL,
    contact_id integer NOT NULL,
    created    date NOT NULL,
    event_date date NOT NULL,
    kind       text NOT NULL,                 -- private | corporate
    value      numeric(12, 2) NOT NULL,
    status     text NOT NULL,                 -- won | lost (по итогу; открытость на дату — по датам)
    closed     date NOT NULL,                 -- дата решения
    event_id   integer
);

CREATE TABLE {schema}.fact_ad_cost (          -- расход на рекламу: день × кампания (или канал без кампаний)
    d        date NOT NULL,
    channel  text NOT NULL,
    campaign text,
    clicks   integer NOT NULL,
    cost     numeric(12, 2) NOT NULL
);

CREATE TABLE {schema}.fact_plan (             -- план выручки (Excel): день × направление
    d         date NOT NULL,
    direction text NOT NULL,
    amount    numeric(14, 2) NOT NULL
);
