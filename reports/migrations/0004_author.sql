-- М4: рабочее пространство автора (задача author-workspace): владелец отчёта, номера и допуск версий, черновики
-- автора, аудит, задачи к источнику для автора, предел слепка и квота.

-- Отчёт занимается при первом создании — черновиком автора или sync каталога; боевой версии до публикации нет (R19a).
ALTER TABLE reports.package
    ADD COLUMN owner text NOT NULL DEFAULT 'directory' CHECK (owner IN ('directory', 'author')),
    ADD COLUMN next_number integer NOT NULL DEFAULT 1,
    ALTER COLUMN version_id DROP NOT NULL,
    ALTER COLUMN published_at DROP NOT NULL;

-- Номер версии в отчёте (n в `report versions`, `/v/{n}`), источник и создатель, первая публикация, допуск (R17, R20).
ALTER TABLE reports.package_version
    ADD COLUMN number integer,
    ADD COLUMN source text,
    ADD COLUMN author text,
    ADD COLUMN key_id text,
    ADD COLUMN published_at timestamptz,
    ADD COLUMN admission jsonb;                        -- {draft_id, run_id, checks, lint, at}; ставится один раз

UPDATE reports.package_version v SET number = x.n, source = v.meta ->> 'source'
FROM (SELECT id, row_number() OVER (PARTITION BY installation, report_id ORDER BY id) AS n
      FROM reports.package_version) x
WHERE x.id = v.id;
UPDATE reports.package_version v SET published_at = p.published_at
FROM reports.package p WHERE p.version_id = v.id;
UPDATE reports.package p SET next_number = coalesce((SELECT max(number) + 1 FROM reports.package_version v
                                                     WHERE v.installation = p.installation
                                                       AND v.report_id = p.report_id), 1);
ALTER TABLE reports.package_version ALTER COLUMN number SET NOT NULL;
CREATE UNIQUE INDEX package_version_number ON reports.package_version (installation, report_id, number);

-- Прогон и документ черновика не видны хосту (R11); размер слепка — для метрики и предела (R33).
ALTER TABLE reports.run
    ADD COLUMN draft boolean NOT NULL DEFAULT false,
    ADD COLUMN snapshot_bytes bigint;
ALTER TABLE reports.document ADD COLUMN draft boolean NOT NULL DEFAULT false;

-- Черновик автора (R10): прогон версии в области автора; удалённый по сроку остаётся строкой с deleted_at (410).
CREATE TABLE reports.author_draft (
    id             text        PRIMARY KEY,
    installation   text        NOT NULL,
    report_id      text        NOT NULL,
    version_id     bigint      REFERENCES reports.package_version (id) ON DELETE SET NULL,
    version        integer     NOT NULL,
    author         text        NOT NULL,
    key_id         text        NOT NULL,
    scope          jsonb       NOT NULL,
    params         jsonb       NOT NULL,
    dedup_key      text        NOT NULL,
    run_id         text        REFERENCES reports.run (id) ON DELETE SET NULL,
    checks         jsonb,                             -- {ok, failed: [...]} — итог проверок прогона
    facts          jsonb,                             -- факты прогона (артефакт facts)
    lint           jsonb,                             -- {ok, issues, warnings} или {error}
    pages          integer,
    rendered_at    timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    deleted_at     timestamptz
);
CREATE UNIQUE INDEX author_draft_live ON reports.author_draft (dedup_key) WHERE deleted_at IS NULL;
CREATE INDEX author_draft_report ON reports.author_draft (installation, report_id, author, created_at DESC);
CREATE INDEX author_draft_run ON reports.author_draft (run_id);

CREATE TABLE reports.author_draft_page (
    draft_id       text        NOT NULL REFERENCES reports.author_draft (id) ON DELETE CASCADE,
    n              integer     NOT NULL,
    png            bytea       NOT NULL,
    PRIMARY KEY (draft_id, n)
);

-- Аудит автора (R21): порядок — по id.
CREATE TABLE reports.author_event (
    id             bigserial   PRIMARY KEY,
    installation   text        NOT NULL,
    report         text        NOT NULL,
    version        integer,
    author         text        NOT NULL,
    key_id         text,
    draft_id       text,
    action         text        NOT NULL,             -- draft | publish | expire
    at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX author_event_report ON reports.author_event (installation, report, id);

-- Описание источника для автора (R3, R29): DSN есть только у worker — API ставит задачу и ждёт ответ.
CREATE TABLE reports.source_query (
    id             text        PRIMARY KEY,
    installation   text        NOT NULL,
    source         text        NOT NULL,
    kind           text        NOT NULL CHECK (kind IN ('tables', 'columns', 'profile')),
    args           jsonb       NOT NULL,
    scope          jsonb       NOT NULL,
    status         text        NOT NULL DEFAULT 'queued'
                               CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    attempts       integer     NOT NULL DEFAULT 0,
    attempt_id     uuid,
    lease_until    timestamptz,
    result         jsonb,
    created_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz
);
CREATE INDEX source_query_active ON reports.source_query (created_at) WHERE status IN ('queued', 'running');

-- Код и сеанс страницы черновика автора (R15).
ALTER TABLE reports.access_code DROP CONSTRAINT access_code_kind_check;
ALTER TABLE reports.access_code ADD CONSTRAINT access_code_kind_check
    CHECK (kind IN ('session', 'link', 'author'));
ALTER TABLE reports.access_code DROP CONSTRAINT access_code_check;
ALTER TABLE reports.access_code ADD CONSTRAINT access_code_check
    CHECK (kind IN ('session', 'author') OR document_id IS NOT NULL);
ALTER TABLE reports.session_token DROP CONSTRAINT session_token_kind_check;
ALTER TABLE reports.session_token ADD CONSTRAINT session_token_kind_check
    CHECK (kind IN ('public', 'session', 'link', 'author'));
