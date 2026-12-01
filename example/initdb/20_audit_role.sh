#!/usr/bin/env bash
# Runs once, on first start of the compose Postgres container (empty
# volume), after 10_readonly_role.sh. Creates the audit schema, its table
# and the INSERT-only role the API writes the query audit log as.
set -euo pipefail

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v audit_user="${APP_DB_AUDIT_USER:-ai_bi_audit_writer}" \
  -v audit_password="${APP_DB_AUDIT_PASSWORD:-audit_pwd}" \
  -v db_name="$POSTGRES_DB" \
  -v ro_user="${APP_DB_READONLY_USER:-ai_bi_readonly}" \
  -f /docker-entrypoint-initdb.d/audit_role.sql.in
