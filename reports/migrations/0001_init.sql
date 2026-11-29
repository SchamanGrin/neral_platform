-- Схема сервиса отчётов (спека reports-service, R5–R11): опубликованные пакеты, задачи sync, очередь прогонов и
-- их события, документы, версии и слепки данных.

CREATE SCHEMA IF NOT EXISTS reports;

-- Артефакт версии пакета: файлы каталога и хэш (R5). Прогоны и HTML версий исполняются из него, а не из каталога.
CREATE TABLE reports.package_version (
    id             bigserial PRIMARY KEY,
    installation   text        NOT NULL,
    report_id      text        NOT NULL,
    hash           text        NOT NULL,
    meta           jsonb       NOT NULL,             -- title, format_version, public, source, params, scope
    files          jsonb       NOT NULL,             -- {относительный путь: base64 содержимого}
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (installation, report_id, hash)
);

-- Опубликованная версия пакета инсталляции.
CREATE TABLE reports.package (
    installation   text        NOT NULL,
    report_id      text        NOT NULL,
    version_id     bigint      NOT NULL REFERENCES reports.package_version (id),
    published_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (installation, report_id)
);

-- Задача публикации каталога пакетов (R5): исполняет worker, у API нет DSN источников.
CREATE TABLE reports.sync (
    id             text        PRIMARY KEY,
    installation   text        NOT NULL,
    status         text        NOT NULL DEFAULT 'queued'
                               CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    attempts       integer     NOT NULL DEFAULT 0,
    attempt_id     uuid,
    lease_until    timestamptz,
    result         jsonb,
    created_at     timestamptz NOT NULL DEFAULT now(),
    started_at     timestamptz,
    finished_at    timestamptz
);
-- Пока прежний sync не завершён, новый запрос получает его id.
CREATE UNIQUE INDEX sync_active ON reports.sync (installation) WHERE status IN ('queued', 'running');

-- Очередь прогонов (R6, R8): аренда lease_until, attempt_id — fencing token попытки.
CREATE TABLE reports.run (
    id                 text        PRIMARY KEY,
    installation       text        NOT NULL,
    report_id          text        NOT NULL,
    package_version_id bigint      NOT NULL REFERENCES reports.package_version (id),
    params             jsonb       NOT NULL,
    context            jsonb       NOT NULL,
    slot               text,
    slot_key           text,
    scope              jsonb       NOT NULL,
    sub                text        NOT NULL,
    dedup_key          text        NOT NULL,
    status             text        NOT NULL DEFAULT 'queued'
                                   CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    attempts           integer     NOT NULL DEFAULT 0,
    attempt_id         uuid,
    lease_until        timestamptz,
    cancel_requested   boolean     NOT NULL DEFAULT false,
    error_code         text,
    error_message      text,
    steps              jsonb       NOT NULL DEFAULT '[]',
    tokens             jsonb,
    cost               numeric,
    trace              jsonb,
    document_id        text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    started_at         timestamptz,
    finished_at        timestamptz
);
-- Повтор того же запроса, пока прогон в полёте, — тот же прогон (двойное нажатие); после завершения — новый.
CREATE UNIQUE INDEX run_dedup_active ON reports.run (dedup_key) WHERE status IN ('queued', 'running');
CREATE INDEX run_active ON reports.run (created_at) WHERE status IN ('queued', 'running');

-- События прогона для SSE (R7): seq — id события, возобновление по Last-Event-ID.
CREATE TABLE reports.run_event (
    seq            bigserial   PRIMARY KEY,
    run_id         text        NOT NULL REFERENCES reports.run (id) ON DELETE CASCADE,
    event          text        NOT NULL,
    data           jsonb       NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX run_event_run ON reports.run_event (run_id, seq);

-- Документ отчёта (R10, R11): область и владелец — из токена запуска; slot_key — ключ слота встроенного блока.
CREATE TABLE reports.document (
    id             text        PRIMARY KEY,
    installation   text        NOT NULL,
    report_id      text        NOT NULL,
    slot           text,
    slot_key       text,
    sub            text        NOT NULL,
    scope          jsonb       NOT NULL,
    context        jsonb       NOT NULL,
    run_id         text,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX document_slot ON reports.document (slot_key, created_at DESC) WHERE slot_key IS NOT NULL;

-- Слепок данных прогона: живёт, пока жив документ (каскад от последней версии через документ).
CREATE TABLE reports.snapshot (
    id             text        PRIMARY KEY,
    document_id    text        NOT NULL REFERENCES reports.document (id) ON DELETE CASCADE,
    content_hash   text        NOT NULL,
    data           bytea       NOT NULL,             -- канонический JSON слепка, gzip
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX snapshot_document ON reports.snapshot (document_id);

-- Неизменяемые версии документа: generated — от прогона, edited — правка (М3).
CREATE TABLE reports.document_version (
    document_id        text        NOT NULL REFERENCES reports.document (id) ON DELETE CASCADE,
    version            integer     NOT NULL,
    status             text        NOT NULL CHECK (status IN ('generated', 'edited')),
    snapshot_id        text        NOT NULL REFERENCES reports.snapshot (id),
    package_version_id bigint      NOT NULL REFERENCES reports.package_version (id),
    document           jsonb       NOT NULL,
    author             text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (document_id, version)
);
CREATE INDEX document_version_snapshot ON reports.document_version (snapshot_id);
