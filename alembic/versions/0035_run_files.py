"""Create the single-owner schema.

The id is the last one of the removed chain, so a database already on it needs no change.
"""

from alembic import op

revision = "0035_run_files"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE datasets (
    id uuid DEFAULT uuidv7() NOT NULL,
    program text NOT NULL,
    name text NOT NULL,
    rows jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT datasets_program_check CHECK ((program = ANY (ARRAY['agent'::text, 'skills'::text, 'memory'::text])))
);

CREATE TABLE files (
    id uuid DEFAULT uuidv7() NOT NULL,
    session_id uuid NOT NULL,
    path text NOT NULL,
    kind text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    object_key text NOT NULL,
    origin_run_id uuid,
    CONSTRAINT ck_files_kind CHECK ((kind = ANY (ARRAY['input'::text, 'artifact'::text])))
);

CREATE TABLE llm_providers (
    id uuid DEFAULT uuidv7() NOT NULL,
    name text NOT NULL,
    dialect text NOT NULL,
    api_mode text DEFAULT 'auto'::text NOT NULL,
    base_url text,
    api_key_ciphertext text,
    api_key_hint text,
    default_model text,
    cached_models_json jsonb,
    last_tested_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    credential_source text DEFAULT 'explicit'::text NOT NULL,
    CONSTRAINT ck_llm_providers_api_mode CHECK ((api_mode = ANY (ARRAY['auto'::text, 'chat'::text, 'responses'::text]))),
    CONSTRAINT ck_llm_providers_branch_env_shape CHECK (((credential_source <> 'branch_env'::text) OR ((dialect = 'neon_ai_gateway'::text) AND (base_url IS NULL) AND (api_key_ciphertext IS NULL) AND (api_key_hint IS NULL)))),
    CONSTRAINT ck_llm_providers_credential_source CHECK ((credential_source = ANY (ARRAY['explicit'::text, 'branch_env'::text]))),
    CONSTRAINT ck_llm_providers_dialect CHECK ((dialect = ANY (ARRAY['openai'::text, 'openai_compatible'::text, 'anthropic'::text, 'gemini'::text, 'openrouter'::text, 'xai'::text, 'groq'::text, 'deepseek'::text, 'ollama'::text, 'vllm'::text, 'typesafe'::text, 'neon_ai_gateway'::text]))),
    CONSTRAINT ck_llm_providers_explicit_gateway CHECK (((dialect <> 'neon_ai_gateway'::text) OR (credential_source <> 'explicit'::text) OR ((NULLIF(btrim(base_url), ''::text) IS NOT NULL) AND (NULLIF(btrim(api_key_ciphertext), ''::text) IS NOT NULL)))),
    CONSTRAINT ck_llm_providers_name_nonempty CHECK ((length(btrim(name)) > 0))
);

CREATE TABLE memories (
    id uuid DEFAULT uuidv7() NOT NULL,
    session_id uuid,
    content text NOT NULL,
    approved boolean DEFAULT false NOT NULL,
    search_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, content)) STORED NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    skill_name text,
    suggested_scope text,
    project_id uuid,
    origin_session_id uuid,
    origin_run_id uuid,
    kind text NOT NULL,
    scope text NOT NULL,
    origin_project_id uuid,
    CONSTRAINT ck_memories_fact_scope CHECK (((kind <> 'fact'::text) OR (scope = ANY (ARRAY['project'::text, 'global'::text])))),
    CONSTRAINT ck_memories_kind CHECK ((kind = ANY (ARRAY['fact'::text, 'procedure'::text]))),
    CONSTRAINT ck_memories_owner CHECK ((((scope = 'session'::text) = (session_id IS NOT NULL)) AND ((scope = 'project'::text) = (project_id IS NOT NULL)))),
    CONSTRAINT ck_memories_scope CHECK ((scope = ANY (ARRAY['session'::text, 'project'::text, 'global'::text])))
);

CREATE TABLE objects (
    key text NOT NULL,
    sha256 character(64) NOT NULL,
    size_bytes bigint NOT NULL,
    search_text text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_objects_sha256 CHECK ((sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_objects_size_bytes CHECK ((size_bytes >= 0))
);

CREATE TABLE optimization_runs (
    id uuid DEFAULT uuidv7() NOT NULL,
    program text NOT NULL,
    kind text NOT NULL,
    dataset text NOT NULL,
    settings jsonb NOT NULL,
    status text DEFAULT 'running'::text NOT NULL,
    progress jsonb DEFAULT '{}'::jsonb NOT NULL,
    scores jsonb DEFAULT '{}'::jsonb NOT NULL,
    cases jsonb DEFAULT '[]'::jsonb NOT NULL,
    changes jsonb DEFAULT '[]'::jsonb NOT NULL,
    state jsonb,
    active boolean DEFAULT false NOT NULL,
    error text,
    mlflow_run_id text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    heartbeat_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    CONSTRAINT optimization_runs_check CHECK (((NOT active) OR ((status = 'completed'::text) AND (state IS NOT NULL)))),
    CONSTRAINT optimization_runs_kind_check CHECK ((kind = ANY (ARRAY['evaluate'::text, 'optimize'::text]))),
    CONSTRAINT optimization_runs_program_check CHECK ((program = ANY (ARRAY['agent'::text, 'skills'::text, 'memory'::text]))),
    CONSTRAINT optimization_runs_status_check CHECK ((status = ANY (ARRAY['running'::text, 'completed'::text, 'failed'::text, 'cancelled'::text])))
);

CREATE TABLE project_files (
    id uuid DEFAULT uuidv7() NOT NULL,
    project_id uuid NOT NULL,
    path text NOT NULL,
    object_key text NOT NULL,
    source_session_id uuid,
    source_file_id uuid,
    source_run_id uuid,
    source_kind text NOT NULL,
    dependency_ids jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    revision bigint NOT NULL,
    CONSTRAINT ck_project_files_revision CHECK ((revision > 0)),
    CONSTRAINT ck_project_files_source_kind CHECK ((source_kind = ANY (ARRAY['input'::text, 'artifact'::text, 'answer'::text, 'edit'::text])))
);

CREATE TABLE projects (
    id uuid DEFAULT uuidv7() NOT NULL,
    name text NOT NULL,
    revision bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    archived_at timestamp with time zone,
    instructions text DEFAULT ''::text NOT NULL,
    skill_allowlist jsonb,
    default_pins jsonb DEFAULT '[]'::jsonb NOT NULL,
    policy_version bigint DEFAULT 0 NOT NULL,
    CONSTRAINT projects_default_pins_check CHECK ((jsonb_typeof(default_pins) = 'array'::text)),
    CONSTRAINT projects_instructions_check CHECK ((octet_length(instructions) <= 2048)),
    CONSTRAINT projects_policy_version_check CHECK ((policy_version >= 0)),
    CONSTRAINT projects_revision_check CHECK ((revision >= 0)),
    CONSTRAINT projects_skill_allowlist_check CHECK (((skill_allowlist IS NULL) OR (jsonb_typeof(skill_allowlist) = 'array'::text)))
);

CREATE TABLE run_files (
    id uuid DEFAULT uuidv7() NOT NULL,
    run_id uuid NOT NULL,
    object_key text NOT NULL,
    path text NOT NULL,
    role text NOT NULL
);

CREATE TABLE runs (
    id uuid DEFAULT uuidv7() NOT NULL,
    session_id uuid NOT NULL,
    prompt text NOT NULL,
    answer text,
    ui_parts jsonb DEFAULT '[]'::jsonb NOT NULL,
    status text DEFAULT 'running'::text NOT NULL,
    error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    project_revision bigint NOT NULL,
    project_inputs jsonb,
    settings_snapshot jsonb,
    project_policy jsonb NOT NULL,
    CONSTRAINT ck_runs_project_revision CHECK ((project_revision >= 0)),
    CONSTRAINT ck_runs_status CHECK ((status = ANY (ARRAY['running'::text, 'completed'::text, 'failed'::text, 'cancelled'::text])))
);

CREATE TABLE sessions (
    id uuid DEFAULT uuidv7() NOT NULL,
    title text NOT NULL,
    daytona_sandbox_id text,
    model_override text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    deleting boolean DEFAULT false NOT NULL,
    sandbox_needs_cleanup boolean DEFAULT false NOT NULL,
    pending_sandbox_name text,
    reasoning_override jsonb,
    project_id uuid NOT NULL
);

CREATE TABLE skills (
    id uuid DEFAULT uuidv7() NOT NULL,
    project_id uuid,
    name text NOT NULL,
    markdown text NOT NULL,
    CONSTRAINT ck_skills_size CHECK (((octet_length(markdown) >= 1) AND (octet_length(markdown) <= 65536)))
);

CREATE TABLE workspace_settings (
    id smallint NOT NULL,
    overrides jsonb DEFAULT '{}'::jsonb CONSTRAINT workspace_settings_overrides_json_not_null NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_workspace_settings_singleton CHECK ((id = 1))
);

CREATE SEQUENCE workspace_settings_id_seq
    AS smallint
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE workspace_settings_id_seq OWNED BY workspace_settings.id;

ALTER TABLE ONLY workspace_settings ALTER COLUMN id SET DEFAULT nextval('workspace_settings_id_seq'::regclass);

ALTER TABLE ONLY datasets
    ADD CONSTRAINT datasets_pkey PRIMARY KEY (id);

ALTER TABLE ONLY datasets
    ADD CONSTRAINT datasets_program_name_key UNIQUE (program, name);

ALTER TABLE ONLY files
    ADD CONSTRAINT files_pkey PRIMARY KEY (id);

ALTER TABLE ONLY llm_providers
    ADD CONSTRAINT llm_providers_pkey PRIMARY KEY (id);

ALTER TABLE ONLY memories
    ADD CONSTRAINT memories_pkey PRIMARY KEY (id);

ALTER TABLE ONLY objects
    ADD CONSTRAINT objects_pkey PRIMARY KEY (key);

ALTER TABLE ONLY optimization_runs
    ADD CONSTRAINT optimization_runs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY project_files
    ADD CONSTRAINT project_files_pkey PRIMARY KEY (id);

ALTER TABLE ONLY project_files
    ADD CONSTRAINT project_files_project_id_revision_key UNIQUE (project_id, revision);

ALTER TABLE ONLY projects
    ADD CONSTRAINT projects_pkey PRIMARY KEY (id);

ALTER TABLE ONLY run_files
    ADD CONSTRAINT run_files_pkey PRIMARY KEY (id);

ALTER TABLE ONLY runs
    ADD CONSTRAINT runs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY sessions
    ADD CONSTRAINT sessions_daytona_sandbox_id_key UNIQUE (daytona_sandbox_id);

ALTER TABLE ONLY sessions
    ADD CONSTRAINT sessions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY skills
    ADD CONSTRAINT skills_pkey PRIMARY KEY (id);

ALTER TABLE ONLY files
    ADD CONSTRAINT uq_files_session_path UNIQUE (session_id, path);

ALTER TABLE ONLY llm_providers
    ADD CONSTRAINT uq_llm_providers_name UNIQUE (name);

ALTER TABLE ONLY memories
    ADD CONSTRAINT uq_memories_origin_run_id UNIQUE (origin_run_id);

ALTER TABLE ONLY skills
    ADD CONSTRAINT uq_skills_name UNIQUE NULLS NOT DISTINCT (project_id, name);

ALTER TABLE ONLY workspace_settings
    ADD CONSTRAINT workspace_settings_pkey PRIMARY KEY (id);

CREATE INDEX idx_files_origin_run_id ON files USING btree (origin_run_id) WHERE (origin_run_id IS NOT NULL);

CREATE INDEX idx_memories_project ON memories USING btree (project_id);

CREATE INDEX idx_memories_search_tsv ON memories USING gin (search_tsv);

CREATE INDEX idx_memories_session_id ON memories USING btree (session_id);

CREATE INDEX idx_project_heads ON project_files USING btree (project_id, path, revision DESC);

CREATE INDEX idx_runs_session ON runs USING btree (session_id, id DESC);

CREATE INDEX ix_files_object_key ON files USING btree (object_key);

CREATE INDEX ix_memories_origin_project_id ON memories USING btree (origin_project_id);

CREATE INDEX ix_memories_origin_session_id ON memories USING btree (origin_session_id);

CREATE INDEX ix_project_files_object_key ON project_files USING btree (object_key);

CREATE INDEX ix_run_files_object_key ON run_files USING btree (object_key);

CREATE INDEX ix_run_files_run_id ON run_files USING btree (run_id);

CREATE INDEX ix_sessions_project_id ON sessions USING btree (project_id);

CREATE UNIQUE INDEX optimization_runs_one_active ON optimization_runs USING btree (program) WHERE active;

CREATE UNIQUE INDEX optimization_runs_one_running ON optimization_runs USING btree (status) WHERE (status = 'running'::text);

CREATE UNIQUE INDEX uq_runs_one_running ON runs USING btree (session_id) WHERE (status = 'running'::text);

ALTER TABLE ONLY files
    ADD CONSTRAINT files_origin_run_id_fkey FOREIGN KEY (origin_run_id) REFERENCES runs(id) ON DELETE SET NULL;

ALTER TABLE ONLY files
    ADD CONSTRAINT files_session_id_fkey FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY files
    ADD CONSTRAINT fk_files_object_key FOREIGN KEY (object_key) REFERENCES objects(key);

ALTER TABLE ONLY project_files
    ADD CONSTRAINT fk_project_files_object_key FOREIGN KEY (object_key) REFERENCES objects(key);

ALTER TABLE ONLY memories
    ADD CONSTRAINT memories_origin_project_id_fkey FOREIGN KEY (origin_project_id) REFERENCES projects(id) ON DELETE SET NULL;

ALTER TABLE ONLY memories
    ADD CONSTRAINT memories_origin_run_id_fkey FOREIGN KEY (origin_run_id) REFERENCES runs(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE ONLY memories
    ADD CONSTRAINT memories_origin_session_id_fkey FOREIGN KEY (origin_session_id) REFERENCES sessions(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE ONLY memories
    ADD CONSTRAINT memories_project_id_fkey FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY memories
    ADD CONSTRAINT memories_session_id_fkey FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY project_files
    ADD CONSTRAINT project_files_project_id_fkey FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE RESTRICT;

ALTER TABLE ONLY run_files
    ADD CONSTRAINT run_files_object_key_fkey FOREIGN KEY (object_key) REFERENCES objects(key);

ALTER TABLE ONLY run_files
    ADD CONSTRAINT run_files_run_id_fkey FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE;

ALTER TABLE ONLY runs
    ADD CONSTRAINT runs_session_id_fkey FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY sessions
    ADD CONSTRAINT sessions_project_id_fkey FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE RESTRICT;

ALTER TABLE ONLY skills
    ADD CONSTRAINT skills_project_id_fkey FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE;
"""


def upgrade() -> None:
    # Sent as written: SQLAlchemy would read the casts and colons as parameters.
    for statement in SCHEMA.split(";\n"):
        if statement.strip():
            op.execute(statement.replace(":", r"\:"))
