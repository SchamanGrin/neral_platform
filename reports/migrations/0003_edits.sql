-- М3: журнал правок (R27) и проверка раскладки правленой версии в исполнителе (R26, R30).

-- Одно сохранение — одна запись; пишется в одной транзакции с версией `edited`.
CREATE TABLE reports.document_edit (
    document_id    text        NOT NULL,
    version        integer     NOT NULL,
    author         text        NOT NULL,
    changes        jsonb       NOT NULL,             -- [{block_id, before, after, had_fact, fact_link_broken}]
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (document_id, version),
    FOREIGN KEY (document_id, version) REFERENCES reports.document_version (document_id, version) ON DELETE CASCADE
);

-- Проверка раскладки листов (браузер есть только у worker): API ставит задачу и ждёт результат.
CREATE TABLE reports.layout_check (
    id                 text        PRIMARY KEY,
    package_version_id bigint      NOT NULL REFERENCES reports.package_version (id),
    document           jsonb       NOT NULL,
    blocks             jsonb       NOT NULL,         -- id правленых блоков: обрезание проверяется у них
    status             text        NOT NULL DEFAULT 'queued'
                                   CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    attempts           integer     NOT NULL DEFAULT 0,
    attempt_id         uuid,
    lease_until        timestamptz,
    result             jsonb,                         -- {issues: [{rule, block, page, detail}]} или {error}
    created_at         timestamptz NOT NULL DEFAULT now(),
    finished_at        timestamptz
);
CREATE INDEX layout_check_active ON reports.layout_check (created_at) WHERE status IN ('queued', 'running');
