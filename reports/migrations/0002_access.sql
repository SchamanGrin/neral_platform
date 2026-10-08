-- М2: коды доступа и токены сеанса сервиса (R16, R19), адрес клиента прогона для лимита public (R16).

ALTER TABLE reports.run ADD COLUMN client_ip text;
CREATE INDEX run_client_ip ON reports.run (installation, client_ip, created_at) WHERE client_ip IS NOT NULL;

-- Одноразовый (session) или многоразовый (link) код; сам код не хранится — только SHA-256.
CREATE TABLE reports.access_code (
    id             text        PRIMARY KEY,
    installation   text        NOT NULL,
    kind           text        NOT NULL CHECK (kind IN ('session', 'link')),
    code_hash      text        NOT NULL UNIQUE,
    document_id    text        REFERENCES reports.document (id) ON DELETE CASCADE,
    sub            text        NOT NULL,
    roles          jsonb       NOT NULL,
    scope          jsonb       NOT NULL,
    reports        jsonb       NOT NULL,
    token_exp      timestamptz,
    expires_at     timestamptz,
    used_at        timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    CHECK (kind = 'session' OR document_id IS NOT NULL)
);
CREATE INDEX access_code_document ON reports.access_code (document_id);

-- Токен сеанса сервиса (Bearer к API): выдан анонимно (public) или обменом кода; хранится только SHA-256.
-- Отзыв ссылки или удаление документа удаляет токены каскадом — следующий запрос получает 401 (R19).
CREATE TABLE reports.session_token (
    token_hash     text        PRIMARY KEY,
    installation   text        NOT NULL,
    kind           text        NOT NULL CHECK (kind IN ('public', 'session', 'link')),
    sub            text        NOT NULL,
    roles          jsonb       NOT NULL,
    scope          jsonb       NOT NULL,
    reports        jsonb       NOT NULL,
    document_id    text        REFERENCES reports.document (id) ON DELETE CASCADE,
    code_id        text        REFERENCES reports.access_code (id) ON DELETE CASCADE,
    expires_at     timestamptz NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX session_token_expires ON reports.session_token (expires_at);
