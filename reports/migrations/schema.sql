-- Эталон схемы reports после всех миграций (scripts/schema-dump.sh). Не править руками.
--
-- PostgreSQL database dump
--

--
-- Name: reports; Type: SCHEMA; Schema: -; Owner: -
--

CREATE SCHEMA reports;

--
-- Name: access_code; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.access_code (
    id text NOT NULL,
    installation text NOT NULL,
    kind text NOT NULL,
    code_hash text NOT NULL,
    document_id text,
    sub text NOT NULL,
    roles jsonb NOT NULL,
    scope jsonb NOT NULL,
    reports jsonb NOT NULL,
    token_exp timestamp with time zone,
    expires_at timestamp with time zone,
    used_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT access_code_check CHECK (((kind = 'session'::text) OR (document_id IS NOT NULL))),
    CONSTRAINT access_code_kind_check CHECK ((kind = ANY (ARRAY['session'::text, 'link'::text])))
);

--
-- Name: document; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.document (
    id text NOT NULL,
    installation text NOT NULL,
    report_id text NOT NULL,
    slot text,
    slot_key text,
    sub text NOT NULL,
    scope jsonb NOT NULL,
    context jsonb NOT NULL,
    run_id text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: document_edit; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.document_edit (
    document_id text NOT NULL,
    version integer NOT NULL,
    author text NOT NULL,
    changes jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: document_version; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.document_version (
    document_id text NOT NULL,
    version integer NOT NULL,
    status text NOT NULL,
    snapshot_id text NOT NULL,
    package_version_id bigint NOT NULL,
    document jsonb NOT NULL,
    author text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT document_version_status_check CHECK ((status = ANY (ARRAY['generated'::text, 'edited'::text])))
);

--
-- Name: layout_check; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.layout_check (
    id text NOT NULL,
    package_version_id bigint NOT NULL,
    document jsonb NOT NULL,
    blocks jsonb NOT NULL,
    status text DEFAULT 'queued'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    attempt_id uuid,
    lease_until timestamp with time zone,
    result jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    CONSTRAINT layout_check_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'running'::text, 'succeeded'::text, 'failed'::text])))
);

--
-- Name: package; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.package (
    installation text NOT NULL,
    report_id text NOT NULL,
    version_id bigint NOT NULL,
    published_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: package_version; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.package_version (
    id bigint NOT NULL,
    installation text NOT NULL,
    report_id text NOT NULL,
    hash text NOT NULL,
    meta jsonb NOT NULL,
    files jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: package_version_id_seq; Type: SEQUENCE; Schema: reports; Owner: -
--

CREATE SEQUENCE reports.package_version_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

--
-- Name: package_version_id_seq; Type: SEQUENCE OWNED BY; Schema: reports; Owner: -
--

ALTER SEQUENCE reports.package_version_id_seq OWNED BY reports.package_version.id;

--
-- Name: run; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.run (
    id text NOT NULL,
    installation text NOT NULL,
    report_id text NOT NULL,
    package_version_id bigint NOT NULL,
    params jsonb NOT NULL,
    context jsonb NOT NULL,
    slot text,
    slot_key text,
    scope jsonb NOT NULL,
    sub text NOT NULL,
    dedup_key text NOT NULL,
    status text DEFAULT 'queued'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    attempt_id uuid,
    lease_until timestamp with time zone,
    cancel_requested boolean DEFAULT false NOT NULL,
    error_code text,
    error_message text,
    steps jsonb DEFAULT '[]'::jsonb NOT NULL,
    tokens jsonb,
    cost numeric,
    trace jsonb,
    document_id text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    client_ip text,
    CONSTRAINT run_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'running'::text, 'succeeded'::text, 'failed'::text, 'cancelled'::text])))
);

--
-- Name: run_event; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.run_event (
    seq bigint NOT NULL,
    run_id text NOT NULL,
    event text NOT NULL,
    data jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: run_event_seq_seq; Type: SEQUENCE; Schema: reports; Owner: -
--

CREATE SEQUENCE reports.run_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

--
-- Name: run_event_seq_seq; Type: SEQUENCE OWNED BY; Schema: reports; Owner: -
--

ALTER SEQUENCE reports.run_event_seq_seq OWNED BY reports.run_event.seq;

--
-- Name: session_token; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.session_token (
    token_hash text NOT NULL,
    installation text NOT NULL,
    kind text NOT NULL,
    sub text NOT NULL,
    roles jsonb NOT NULL,
    scope jsonb NOT NULL,
    reports jsonb NOT NULL,
    document_id text,
    code_id text,
    expires_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT session_token_kind_check CHECK ((kind = ANY (ARRAY['public'::text, 'session'::text, 'link'::text])))
);

--
-- Name: snapshot; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.snapshot (
    id text NOT NULL,
    document_id text NOT NULL,
    content_hash text NOT NULL,
    data bytea NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: sync; Type: TABLE; Schema: reports; Owner: -
--

CREATE TABLE reports.sync (
    id text NOT NULL,
    installation text NOT NULL,
    status text DEFAULT 'queued'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    attempt_id uuid,
    lease_until timestamp with time zone,
    result jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    CONSTRAINT sync_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'running'::text, 'succeeded'::text, 'failed'::text])))
);

--
-- Name: package_version id; Type: DEFAULT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.package_version ALTER COLUMN id SET DEFAULT nextval('reports.package_version_id_seq'::regclass);

--
-- Name: run_event seq; Type: DEFAULT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.run_event ALTER COLUMN seq SET DEFAULT nextval('reports.run_event_seq_seq'::regclass);

--
-- Name: access_code access_code_code_hash_key; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.access_code
    ADD CONSTRAINT access_code_code_hash_key UNIQUE (code_hash);

--
-- Name: access_code access_code_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.access_code
    ADD CONSTRAINT access_code_pkey PRIMARY KEY (id);

--
-- Name: document_edit document_edit_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.document_edit
    ADD CONSTRAINT document_edit_pkey PRIMARY KEY (document_id, version);

--
-- Name: document document_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.document
    ADD CONSTRAINT document_pkey PRIMARY KEY (id);

--
-- Name: document_version document_version_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.document_version
    ADD CONSTRAINT document_version_pkey PRIMARY KEY (document_id, version);

--
-- Name: layout_check layout_check_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.layout_check
    ADD CONSTRAINT layout_check_pkey PRIMARY KEY (id);

--
-- Name: package package_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.package
    ADD CONSTRAINT package_pkey PRIMARY KEY (installation, report_id);

--
-- Name: package_version package_version_installation_report_id_hash_key; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.package_version
    ADD CONSTRAINT package_version_installation_report_id_hash_key UNIQUE (installation, report_id, hash);

--
-- Name: package_version package_version_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.package_version
    ADD CONSTRAINT package_version_pkey PRIMARY KEY (id);

--
-- Name: run_event run_event_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.run_event
    ADD CONSTRAINT run_event_pkey PRIMARY KEY (seq);

--
-- Name: run run_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.run
    ADD CONSTRAINT run_pkey PRIMARY KEY (id);

--
-- Name: session_token session_token_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.session_token
    ADD CONSTRAINT session_token_pkey PRIMARY KEY (token_hash);

--
-- Name: snapshot snapshot_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.snapshot
    ADD CONSTRAINT snapshot_pkey PRIMARY KEY (id);

--
-- Name: sync sync_pkey; Type: CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.sync
    ADD CONSTRAINT sync_pkey PRIMARY KEY (id);

--
-- Name: access_code_document; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX access_code_document ON reports.access_code USING btree (document_id);

--
-- Name: document_slot; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX document_slot ON reports.document USING btree (slot_key, created_at DESC) WHERE (slot_key IS NOT NULL);

--
-- Name: document_version_snapshot; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX document_version_snapshot ON reports.document_version USING btree (snapshot_id);

--
-- Name: layout_check_active; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX layout_check_active ON reports.layout_check USING btree (created_at) WHERE (status = ANY (ARRAY['queued'::text, 'running'::text]));

--
-- Name: run_active; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX run_active ON reports.run USING btree (created_at) WHERE (status = ANY (ARRAY['queued'::text, 'running'::text]));

--
-- Name: run_client_ip; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX run_client_ip ON reports.run USING btree (installation, client_ip, created_at) WHERE (client_ip IS NOT NULL);

--
-- Name: run_dedup_active; Type: INDEX; Schema: reports; Owner: -
--

CREATE UNIQUE INDEX run_dedup_active ON reports.run USING btree (dedup_key) WHERE (status = ANY (ARRAY['queued'::text, 'running'::text]));

--
-- Name: run_event_run; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX run_event_run ON reports.run_event USING btree (run_id, seq);

--
-- Name: session_token_expires; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX session_token_expires ON reports.session_token USING btree (expires_at);

--
-- Name: snapshot_document; Type: INDEX; Schema: reports; Owner: -
--

CREATE INDEX snapshot_document ON reports.snapshot USING btree (document_id);

--
-- Name: sync_active; Type: INDEX; Schema: reports; Owner: -
--

CREATE UNIQUE INDEX sync_active ON reports.sync USING btree (installation) WHERE (status = ANY (ARRAY['queued'::text, 'running'::text]));

--
-- Name: access_code access_code_document_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.access_code
    ADD CONSTRAINT access_code_document_id_fkey FOREIGN KEY (document_id) REFERENCES reports.document(id) ON DELETE CASCADE;

--
-- Name: document_edit document_edit_document_id_version_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.document_edit
    ADD CONSTRAINT document_edit_document_id_version_fkey FOREIGN KEY (document_id, version) REFERENCES reports.document_version(document_id, version) ON DELETE CASCADE;

--
-- Name: document_version document_version_document_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.document_version
    ADD CONSTRAINT document_version_document_id_fkey FOREIGN KEY (document_id) REFERENCES reports.document(id) ON DELETE CASCADE;

--
-- Name: document_version document_version_package_version_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.document_version
    ADD CONSTRAINT document_version_package_version_id_fkey FOREIGN KEY (package_version_id) REFERENCES reports.package_version(id);

--
-- Name: document_version document_version_snapshot_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.document_version
    ADD CONSTRAINT document_version_snapshot_id_fkey FOREIGN KEY (snapshot_id) REFERENCES reports.snapshot(id);

--
-- Name: layout_check layout_check_package_version_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.layout_check
    ADD CONSTRAINT layout_check_package_version_id_fkey FOREIGN KEY (package_version_id) REFERENCES reports.package_version(id);

--
-- Name: package package_version_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.package
    ADD CONSTRAINT package_version_id_fkey FOREIGN KEY (version_id) REFERENCES reports.package_version(id);

--
-- Name: run_event run_event_run_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.run_event
    ADD CONSTRAINT run_event_run_id_fkey FOREIGN KEY (run_id) REFERENCES reports.run(id) ON DELETE CASCADE;

--
-- Name: run run_package_version_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.run
    ADD CONSTRAINT run_package_version_id_fkey FOREIGN KEY (package_version_id) REFERENCES reports.package_version(id);

--
-- Name: session_token session_token_code_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.session_token
    ADD CONSTRAINT session_token_code_id_fkey FOREIGN KEY (code_id) REFERENCES reports.access_code(id) ON DELETE CASCADE;

--
-- Name: session_token session_token_document_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.session_token
    ADD CONSTRAINT session_token_document_id_fkey FOREIGN KEY (document_id) REFERENCES reports.document(id) ON DELETE CASCADE;

--
-- Name: snapshot snapshot_document_id_fkey; Type: FK CONSTRAINT; Schema: reports; Owner: -
--

ALTER TABLE ONLY reports.snapshot
    ADD CONSTRAINT snapshot_document_id_fkey FOREIGN KEY (document_id) REFERENCES reports.document(id) ON DELETE CASCADE;

--
-- PostgreSQL database dump complete
--

