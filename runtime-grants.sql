-- Run as the database/schema owner after read-api-grants.sql.
-- Supply the two retiring login roles with -v bot_role=... -v panel_role=....
\set ON_ERROR_STOP on
SELECT current_database() AS shop_database \gset
BEGIN;
REVOKE ALL ON DATABASE :"shop_database" FROM PUBLIC, :"bot_role", :"panel_role";
REVOKE ALL ON SCHEMA public FROM PUBLIC, :"bot_role", :"panel_role";
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, :"bot_role", :"panel_role";
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, :"bot_role", :"panel_role";

-- PostgreSQL tracks column grants separately from table grants.
SELECT format('REVOKE ALL (%I) ON TABLE %I.%I FROM PUBLIC, %I, %I',
    a.attname, n.nspname, c.relname, :'bot_role', :'panel_role')
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND a.attnum > 0 AND NOT a.attisdropped AND a.attacl IS NOT NULL
\gexec
COMMIT;
