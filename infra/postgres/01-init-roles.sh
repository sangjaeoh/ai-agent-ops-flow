#!/usr/bin/env bash
set -euo pipefail

# 주의: /docker-entrypoint-initdb.d/ 스크립트는 빈 pg_data 볼륨 최초 기동 시에만 실행된다.
# 기존 볼륨에서 역할 비밀번호를 로테이션할 때는 `ALTER ROLE <role> WITH PASSWORD '...'`를 별도 실행해야 한다.
APP_ENV_LOWER="$(printf '%s' "${APP_ENV:-local}" | tr '[:upper:]' '[:lower:]')"
PG_SUPERUSER="${POSTGRES_USER:-postgres}"
PRIMARY_DB="${POSTGRES_DB:-ops_flow}"
TEST_DB="ops_flow_test"
OPS_API_RW_PASS="${OPS_API_RW_PASSWORD:-ops_rw_pass}"
KNOWLEDGE_RW_PASS="${KNOWLEDGE_RW_PASSWORD:-knowledge_rw_pass}"
MCP_RO_PASS="${MCP_RO_PASSWORD:-mcp_ro_pass}"

psql -v ON_ERROR_STOP=1 \
    --username "$PG_SUPERUSER" \
    --dbname "$PRIMARY_DB" \
    -v ops_api_rw_pass="$OPS_API_RW_PASS" \
    -v knowledge_rw_pass="$KNOWLEDGE_RW_PASS" \
    -v mcp_ro_pass="$MCP_RO_PASS" <<-'EOSQL'
SELECT set_config('app.ops_api_rw_pass', :'ops_api_rw_pass', false);
SELECT set_config('app.knowledge_rw_pass', :'knowledge_rw_pass', false);
SELECT set_config('app.mcp_ro_pass', :'mcp_ro_pass', false);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ops_api_rw') THEN
        EXECUTE format('CREATE ROLE ops_api_rw LOGIN PASSWORD %L', current_setting('app.ops_api_rw_pass'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'knowledge_rw') THEN
        EXECUTE format('CREATE ROLE knowledge_rw LOGIN PASSWORD %L', current_setting('app.knowledge_rw_pass'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_readonly') THEN
        EXECUTE format('CREATE ROLE mcp_readonly LOGIN PASSWORD %L', current_setting('app.mcp_ro_pass'));
    END IF;
END
$$;
ALTER ROLE ops_api_rw SET search_path = ops;
ALTER ROLE ops_api_rw SET statement_timeout = '15s';
ALTER ROLE ops_api_rw SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE knowledge_rw SET search_path = knowledge, extensions;
ALTER ROLE knowledge_rw SET statement_timeout = '15s';
ALTER ROLE knowledge_rw SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE mcp_readonly SET search_path = ops;
ALTER ROLE mcp_readonly SET statement_timeout = '10s';
ALTER ROLE mcp_readonly SET idle_in_transaction_session_timeout = '30s';
EOSQL

TARGET_DBS=("$PRIMARY_DB")
if [ "$APP_ENV_LOWER" = "local" ]; then
    if [ "$(psql -tAc "SELECT 1 FROM pg_database WHERE datname = '${TEST_DB}'" --username "$PG_SUPERUSER" --dbname "$PRIMARY_DB")" != "1" ]; then
        psql -v ON_ERROR_STOP=1 --username "$PG_SUPERUSER" --dbname "$PRIMARY_DB" -v test_db="$TEST_DB" <<-'EOSQL'
SELECT format('CREATE DATABASE %I', :'test_db') \gexec
EOSQL
    fi
    TARGET_DBS+=("$TEST_DB")
fi

for db in "${TARGET_DBS[@]}"; do
    psql -v ON_ERROR_STOP=1 --username "$PG_SUPERUSER" --dbname "$db" -v target_db="$db" <<-'EOSQL'
CREATE SCHEMA IF NOT EXISTS ops;
CREATE SCHEMA IF NOT EXISTS knowledge;
CREATE SCHEMA IF NOT EXISTS extensions;
CREATE EXTENSION IF NOT EXISTS vector SCHEMA extensions;
CREATE EXTENSION IF NOT EXISTS pg_bigm SCHEMA extensions;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SELECT format('GRANT CONNECT ON DATABASE %I TO ops_api_rw, knowledge_rw, mcp_readonly', :'target_db') \gexec
GRANT USAGE ON SCHEMA ops TO ops_api_rw, mcp_readonly;
GRANT USAGE ON SCHEMA knowledge, extensions TO knowledge_rw;
EOSQL
done
