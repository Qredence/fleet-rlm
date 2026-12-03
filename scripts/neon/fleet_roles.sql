-- Run as the database owner inside the guarded rehearsal transaction.
-- Schema-only copies keep these role names but restore table ownership to the
-- branch owner, so the statements below are safe to repeat.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_migrator') THEN
        EXECUTE 'CREATE ROLE app_migrator LOGIN NOSUPERUSER NOCREATEDB '
            'NOCREATEROLE NOREPLICATION NOBYPASSRLS';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
        EXECUTE 'CREATE ROLE app_runtime LOGIN NOSUPERUSER NOCREATEDB '
            'NOCREATEROLE NOREPLICATION NOBYPASSRLS';
    END IF;
END $$;
GRANT app_migrator TO CURRENT_USER;

DO $$
DECLARE
    relation regclass;
    db text := current_database();
BEGIN
    EXECUTE format('REVOKE CREATE, TEMP ON DATABASE %I FROM PUBLIC', db);
    EXECUTE format('GRANT CONNECT, TEMP, CREATE ON DATABASE %I TO app_migrator', db);
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO app_runtime', db);
    ALTER SCHEMA public OWNER TO app_migrator;
    EXECUTE format('REVOKE CREATE ON DATABASE %I FROM app_migrator', db);
    REVOKE CREATE ON SCHEMA public FROM PUBLIC;
    GRANT USAGE ON SCHEMA public TO app_runtime;

    -- Transfer Fleet relations only. Extension-owned objects retain their owner.
    FOR relation IN
        SELECT c.oid::regclass FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
          AND c.relname IN ('sessions', 'runs', 'files', 'memories', 'workspace_settings',
              'workspace_object_cleanup', 'llm_providers', 'optimization_datasets',
              'optimization_jobs', 'optimization_promotions', 'alembic_version')
    LOOP
        EXECUTE format('ALTER TABLE %s OWNER TO app_migrator', relation);
        EXECUTE format('GRANT SELECT ON %s TO app_runtime', relation);
        IF relation <> 'public.alembic_version'::regclass THEN
            EXECUTE format('GRANT INSERT, UPDATE, DELETE ON %s TO app_runtime', relation);
        END IF;
    END LOOP;
END $$;

ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO app_runtime;
ALTER SEQUENCE IF EXISTS public.workspace_settings_id_seq OWNER TO app_migrator;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO app_runtime;
