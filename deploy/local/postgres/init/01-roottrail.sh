#!/bin/sh
# Runs once, on first start of an empty data volume (docker-entrypoint-initdb.d).
# LOCAL-ONLY passwords come from deploy/local/.env.
#  - roottrail_migrator : DDL rights in database "roottrail" (Flyway / migrate-only mode)
#  - roottrail_app      : runtime role, CONNECT only; DML is granted by the migrations (no DDL)
#  - roottrail_retention: partition drop/purge role; grants also come from the migrations
#  - mmuser / mattermost: Mattermost's own database on the same server
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v migrator_pw="$ROOTTRAIL_MIGRATOR_PASSWORD" \
  -v app_pw="$ROOTTRAIL_APP_PASSWORD" \
  -v retention_pw="$ROOTTRAIL_RETENTION_PASSWORD" \
  -v mm_pw="$MATTERMOST_DB_PASSWORD" <<'EOSQL'
CREATE ROLE roottrail_migrator LOGIN PASSWORD :'migrator_pw';
CREATE ROLE roottrail_app       LOGIN PASSWORD :'app_pw' NOCREATEDB NOCREATEROLE;
CREATE ROLE roottrail_retention LOGIN PASSWORD :'retention_pw' NOCREATEDB NOCREATEROLE;

REVOKE ALL ON DATABASE roottrail FROM PUBLIC;
GRANT CONNECT, CREATE, TEMPORARY ON DATABASE roottrail TO roottrail_migrator;
GRANT CONNECT, TEMPORARY ON DATABASE roottrail TO roottrail_app, roottrail_retention;

CREATE ROLE mmuser LOGIN PASSWORD :'mm_pw';
CREATE DATABASE mattermost OWNER mmuser;

\connect roottrail
CREATE EXTENSION IF NOT EXISTS vector;
-- No one but the owner creates objects in public (PG15+ default, made explicit).
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
EOSQL
