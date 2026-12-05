DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tempcontrol_operator') THEN
        CREATE ROLE tempcontrol_operator NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tempcontrol_reporter') THEN
        CREATE ROLE tempcontrol_reporter NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tempcontrol_admin') THEN
        CREATE ROLE tempcontrol_admin NOLOGIN;
    END IF;
END
$$;

GRANT tempcontrol_operator, tempcontrol_reporter TO tempcontrol_admin;
REVOKE CONNECT, TEMPORARY ON DATABASE temperature_control FROM PUBLIC;
GRANT CONNECT ON DATABASE temperature_control TO tempcontrol_operator, tempcontrol_reporter, tempcontrol_admin;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO tempcontrol_operator, tempcontrol_reporter;
GRANT SELECT ON rooms, settings, readings, exceedance_cases TO tempcontrol_operator, tempcontrol_reporter;
GRANT INSERT ON rooms, settings, readings, exceedance_cases TO tempcontrol_operator;
GRANT UPDATE (id) ON rooms TO tempcontrol_operator;
GRANT UPDATE (min_temperature, max_temperature, threshold, updated_at) ON settings TO tempcontrol_operator;
GRANT UPDATE (ended_at) ON exceedance_cases TO tempcontrol_operator;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO tempcontrol_operator;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO tempcontrol_admin;

CREATE SCHEMA IF NOT EXISTS tc_security;
REVOKE ALL ON SCHEMA tc_security FROM PUBLIC;
GRANT USAGE ON SCHEMA tc_security TO tempcontrol_admin;

CREATE OR REPLACE FUNCTION tc_security.accounts()
RETURNS TABLE(username text, profile text, enabled boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
AS $$
    SELECT r.rolname::text,
           CASE WHEN pg_has_role(r.oid, 'tempcontrol_operator', 'MEMBER') THEN 'operator' ELSE 'reporter' END,
           r.rolcanlogin
    FROM pg_roles AS r
    WHERE r.rolname ~ '^tc_[a-z][a-z0-9_]{0,26}$'
      AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)
      AND NOT pg_has_role(r.oid, 'tempcontrol_admin', 'MEMBER')
      AND shobj_description(r.oid, 'pg_authid') = 'tempcontrol-managed'
      AND EXISTS (
          SELECT FROM pg_auth_members AS m JOIN pg_roles AS g ON g.oid = m.roleid
          WHERE m.member = r.oid AND g.rolname IN ('tempcontrol_operator', 'tempcontrol_reporter')
      )
    ORDER BY r.rolname;
$$;

CREATE OR REPLACE FUNCTION tc_security.save_account(
    username text, new_profile text, enabled boolean, new_password text, create_new boolean
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog
SET password_encryption = 'scram-sha-256'
AS $$
DECLARE
    group_name text;
BEGIN
    IF username IS NULL OR username !~ '^tc_[a-z][a-z0-9_]{0,26}$' OR username = 'tc_admin' THEN
        RAISE EXCEPTION 'invalid account name' USING ERRCODE = '22023';
    END IF;
    IF new_profile IS NULL OR new_profile NOT IN ('operator', 'reporter') OR enabled IS NULL OR create_new IS NULL THEN
        RAISE EXCEPTION 'invalid account profile' USING ERRCODE = '22023';
    END IF;
    IF (create_new AND new_password IS NULL)
       OR (new_password IS NOT NULL AND (length(new_password) NOT BETWEEN 8 AND 128
                                       OR new_password ~ '^SCRAM-SHA-256\$|^md5[0-9a-f]{32}$')) THEN
        RAISE EXCEPTION 'invalid account password' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(284193162);
    IF create_new THEN
        EXECUTE format('CREATE ROLE %I INHERIT NOLOGIN PASSWORD %L', username, new_password);
        EXECUTE format('COMMENT ON ROLE %I IS %L', username, 'tempcontrol-managed');
    ELSE
        IF NOT EXISTS (SELECT FROM tc_security.accounts() AS a WHERE a.username = save_account.username) THEN
            RAISE EXCEPTION 'account not managed by tempcontrol' USING ERRCODE = '22023';
        END IF;
        IF new_password IS NOT NULL THEN
            EXECUTE format('ALTER ROLE %I PASSWORD %L', username, new_password);
        END IF;
        EXECUTE format('REVOKE tempcontrol_operator, tempcontrol_reporter FROM %I', username);
    END IF;
    group_name := 'tempcontrol_' || new_profile;
    EXECUTE format('GRANT %I TO %I', group_name, username);
    IF enabled THEN
        EXECUTE format('ALTER ROLE %I LOGIN', username);
    ELSE
        EXECUTE format('ALTER ROLE %I NOLOGIN', username);
        PERFORM pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = username;
    END IF;
END;
$$;

REVOKE ALL ON FUNCTION tc_security.accounts() FROM PUBLIC;
REVOKE ALL ON FUNCTION tc_security.save_account(text, text, boolean, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tc_security.accounts() TO tempcontrol_admin;
GRANT EXECUTE ON FUNCTION tc_security.save_account(text, text, boolean, text, boolean) TO tempcontrol_admin;
