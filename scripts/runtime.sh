#!/bin/sh
set -eu
if [ "$#" -gt 1 ] || { [ "$#" -eq 1 ] && [ "$1" != "--demo" ]; }; then
    echo "Usage: ./scripts/runtime.sh [--demo]" >&2
    exit 64
fi

root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
runtime="$root/runtime"
env_file="$runtime/.env"
compose_file="$runtime/compose.yaml"

random_hex() {
    od -An -N "$1" -tx1 /dev/urandom | tr -d ' \n'
}

if [ -L "$env_file" ]; then
    echo "runtime/.env must be a regular file" >&2
    exit 1
fi

if [ ! -e "$env_file" ]; then
    umask 077
    {
        printf 'TWINBI_PROJECT_NAME=twinbi\n'
        printf 'WEB_PORT=%s\n' "${TWINBI_INITIAL_WEB_PORT:-5173}"
        printf 'ODOO_COST_PORT=%s\n' "${TWINBI_INITIAL_ODOO_COST_PORT:-18069}"
        printf 'POSTGRES_PASSWORD=%s\n' "$(random_hex 32)"
        printf 'SUPERSET_SECRET_KEY=%s\n' "$(random_hex 64)"
        printf 'SUPERSET_CONTROL_PASSWORD=%s\n' "$(random_hex 32)"
        printf 'SUPERSET_QUERY_PASSWORD=%s\n' "$(random_hex 32)"
        printf 'TWINBI_SESSION_SECRET=%s\n' "$(random_hex 64)"
        printf 'TWINBI_SOURCE_SECRET=%s\n' "$(random_hex 64)"
        printf 'MANAGED_INGEST_PASSWORD=%s\n' "$(random_hex 32)"
        printf 'MANAGED_READER_PASSWORD=%s\n' "$(random_hex 32)"
    } > "$env_file"
fi

if [ ! -f "$env_file" ]; then
    echo "runtime/.env must be a regular file" >&2
    exit 1
fi
chmod 600 "$env_file"

append_secret() {
    name=$1
    bytes=$2
    if ! grep -q "^${name}=" "$env_file"; then
        umask 077
        printf '%s=%s\n' "$name" "$(random_hex "$bytes")" >> "$env_file"
    fi
}

append_secret TWINBI_SESSION_SECRET 64
append_secret SUPERSET_CONTROL_PASSWORD 32
append_secret SUPERSET_QUERY_PASSWORD 32
append_secret TWINBI_SOURCE_SECRET 64
append_secret MANAGED_INGEST_PASSWORD 32
append_secret MANAGED_READER_PASSWORD 32
append_secret ODOO_COST_ADMIN_PASSWORD 32
append_secret ODOO_COST_READER_PASSWORD 32
append_secret ODOO_COST_DB_PASSWORD 32

case $(uname -s) in
    Darwin) mode=$(stat -f '%Lp' "$env_file") ;;
    *) mode=$(stat -c '%a' "$env_file") ;;
esac
[ "$mode" = 600 ] || { echo "runtime/.env must have mode 0600" >&2; exit 1; }
for secret_spec in POSTGRES_PASSWORD:64 SUPERSET_SECRET_KEY:128 \
    SUPERSET_CONTROL_PASSWORD:64 SUPERSET_QUERY_PASSWORD:64 \
    TWINBI_SESSION_SECRET:128 \
    TWINBI_SOURCE_SECRET:128 MANAGED_INGEST_PASSWORD:64 MANAGED_READER_PASSWORD:64 \
    ODOO_COST_ADMIN_PASSWORD:64 ODOO_COST_READER_PASSWORD:64 ODOO_COST_DB_PASSWORD:64
do
    secret_name=${secret_spec%:*}
    secret_length=${secret_spec#*:}
    grep -Eq "^${secret_name}=[0-9a-f]{${secret_length}}$" "$env_file" || {
        echo "runtime/.env has an invalid ${secret_name}" >&2
        exit 1
    }
done

compose() {
    env \
        -u COMPOSE_PROJECT_NAME \
        -u TWINBI_PROJECT_NAME \
        -u WEB_PORT \
        -u API_PORT \
        -u SUPERSET_PORT \
        -u POSTGRES_PASSWORD \
        -u SUPERSET_SECRET_KEY \
        -u SUPERSET_CONTROL_PASSWORD \
        -u SUPERSET_QUERY_PASSWORD \
        -u TWINBI_SESSION_SECRET \
        -u OIDC_FIXTURE_SECRET \
        -u TWINBI_OIDC_CLIENT_SECRET \
        -u SUPERSET_OIDC_CLIENT_SECRET \
        -u TWINBI_SOURCE_SECRET \
        -u MANAGED_INGEST_PASSWORD \
        -u MANAGED_READER_PASSWORD \
        -u ODOO_COST_ADMIN_PASSWORD \
        -u ODOO_COST_READER_PASSWORD \
        -u ODOO_COST_DB_PASSWORD \
        -u ODOO_COST_PORT \
        docker compose --env-file "$env_file" -f "$compose_file" "$@"
}

images=$(compose config --images)
python3 "$root/scripts/validate-source-policy"
printf '%s\n' "$images" | grep -Fqx 'postgres:16.15-alpine@sha256:cf78e76683b9ca8c5733cbbdce6c9262b45b6767934dd0a95e671f9a0fc20685'
printf '%s\n' "$images" | grep -Fqx 'odoo:19.0-20260817@sha256:f99ffac95cb39a0924622ea4118481c95651d9c84187e5b30a21c2cc4419c7dd'
printf '%s\n' "$images" | grep -Fqx 'nginx:1.28.0-alpine@sha256:30f1c0d78e0ad60901648be663a710bdadf19e4c10ac6782c235200619158284'
printf '%s\n' "$images" | grep -Eq -- '-superset:6\.1\.0$'
grep -Fqx 'FROM apache/superset:6.1.0@sha256:d4bc02540ccd550acf71ca346bca2ef7938913917fe97ac76653cf7d2119589a' "$runtime/superset-image/Dockerfile"
! grep -Fq 'class StateUpdate' "$runtime/api/app.py"
! grep -Fq '/guest-token' "$runtime/api/app.py"
! grep -Fq 'EMBEDDED_SUPERSET' "$runtime/superset_config.py"
! grep -Fq 'SUPERSET_GUEST_TOKEN_SECRET' "$compose_file"
! grep -Fq 'SUPERSET_SERVICE_PASSWORD' "$compose_file"
grep -Fq 'AUTH_TYPE = AUTH_DB' "$runtime/superset_config.py"
grep -Fq 'AUTH_USER_REGISTRATION = False' "$runtime/superset_config.py"
! grep -Fq 'AUTH_REMOTE_USER' "$runtime/superset_config.py"

if ! docker info >/dev/null 2>&1; then
    echo "Docker daemon is not running; start it and rerun ./scripts/runtime.sh" >&2
    exit 1
fi

project=$(compose config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')
compose_ids=$(docker ps -aq --filter 'label=com.docker.compose.project')
for container_id in $compose_ids; do
    compose_labels=$(docker inspect -f '{{json .Config.Labels}}' "$container_id")
    printf '%s\n' "$compose_labels" | python3 -c '
import json, sys
try:
    labels = json.load(sys.stdin)
    owner = labels["com.docker.compose.project"]
    if not isinstance(owner, str) or not owner:
        raise ValueError
except (ValueError, KeyError, TypeError):
    sys.exit("Cannot verify Compose project ownership; runtime was not started.")
if owner == sys.argv[1] or owner == "twinbi" or owner.startswith("twinbi-"):
    directory = labels.get("com.docker.compose.project.working_dir")
    if not isinstance(directory, str) or not directory:
        sys.exit("Cannot verify Compose project ownership; runtime was not started.")
    if owner != sys.argv[1] or directory != sys.argv[2]:
        sys.exit("Another TwinBI runtime owns this Docker environment; runtime was not started.")
' "$project" "$runtime"
done

"$root/scripts/agent.sh" start
legacy_oidc=$(docker ps -q --filter "label=com.docker.compose.project=$project" --filter 'label=com.docker.compose.service=oidc')
if [ -n "$legacy_oidc" ]; then
    docker stop $legacy_oidc >/dev/null
    echo "Stopped this project's retired OIDC fixture; its container and data were preserved."
fi
compose up --build --wait --wait-timeout 300

manifest_file="$runtime/mini_erp_v1.manifest.json"
bootstrap_output=$(compose run --rm --no-deps superset-bootstrap)
manifest=$(printf '%s\n' "$bootstrap_output" | sed -n 's/^TWINBI_MANIFEST //p' | tail -n 1)
[ -n "$manifest" ] || {
    printf '%s\n' "$bootstrap_output" >&2
    echo "Superset bootstrap did not emit a manifest" >&2
    exit 1
}

port() {
    endpoint=$(compose port "$1" "$2")
    [ -n "$endpoint" ]
    printf '%s\n' "${endpoint##*:}"
}

web_port=$(port gateway 8080)
no_public_port() {
    mapped=$(compose port "$1" "$2" 2>/dev/null || :)
    [ -z "$mapped" ] || [ "$mapped" = :0 ]
}
no_public_port web 5173
no_public_port api 8000
no_public_port superset 8088
no_public_port managed-db 5432

web_health=$(curl -fsS --max-time 10 "http://localhost:$web_port/chat/")
case "$web_health" in
    *'<title>TwinBI</title>'*) ;;
    *) exit 1 ;;
esac
api_health=$(curl -fsS --max-time 10 "http://localhost:$web_port/api/health")
[ "$api_health" = '{"status":"ok","version":"0.1.0","database":"twinbi_app","migration":21}' ]
compose exec -T superset python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/health', timeout=5).read()"

superset_version=$(compose exec -T superset python -c "from importlib.metadata import version; print(version('apache-superset'))")
[ "$superset_version" = 6.1.0 ]
[ "$(compose exec -T superset python -c 'import psycopg2; print(psycopg2.__version__.split()[0])')" = 2.9.9 ]

app_database=$(compose exec -T app-db psql -U twinbi -d twinbi_app -Atqc 'SELECT current_database()')
superset_database=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc 'SELECT current_database()')
compose exec -T managed-db psql -U twinbi -d twinbi_managed -v ON_ERROR_STOP=1 -qc "ALTER ROLE twinbi_reader SET temp_file_limit = '32MB'"
[ "$app_database" = twinbi_app ]
[ "$superset_database" = twinbi_superset ]
[ "$app_database" != "$superset_database" ]
[ "$(compose exec -T app-db psql -U twinbi -d twinbi_app -Atqc 'SELECT max(version) FROM schema_migrations')" = 21 ]
superset_migrations=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc 'SELECT count(*) FROM alembic_version')
[ "$superset_migrations" -ge 1 ]
app_schema_isolated=$(compose exec -T app-db psql -U twinbi -d twinbi_app -Atqc "SELECT to_regclass('public.alembic_version') IS NULL")
superset_schema_isolated=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "SELECT to_regclass('public.schema_migrations') IS NULL")
[ "$app_schema_isolated" = t ]
[ "$superset_schema_isolated" = t ]

legacy_issuer_access=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "
    SELECT
        COALESCE((
            SELECT CASE WHEN active THEN 1 ELSE 0 END
            FROM ab_user
            WHERE username = 'twinbi_guest_token'
        ), 0)
        + (SELECT count(*) FROM ab_user AS app_user
           JOIN ab_user_role AS user_role ON user_role.user_id = app_user.id
           WHERE app_user.username = 'twinbi_guest_token')
        + (SELECT count(*) FROM ab_role AS role
           JOIN ab_permission_view_role AS role_permission
             ON role_permission.role_id = role.id
           WHERE role.name = 'TwinBIGuestTokenIssuer')
")
[ "$legacy_issuer_access" = 0 ]

control_access=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "
    SELECT
        (SELECT count(*) FROM ab_user AS app_user
         JOIN ab_user_role AS user_role ON user_role.user_id = app_user.id
         JOIN ab_role AS role ON role.id = user_role.role_id
         WHERE app_user.username = 'twinbi_control'
           AND app_user.active
           AND role.name = 'TwinBIControl')
        || ':' ||
        (SELECT count(*) FROM ab_role AS role
         JOIN ab_permission_view_role AS role_permission
           ON role_permission.role_id = role.id
         JOIN ab_permission_view AS permission_view
           ON permission_view.id = role_permission.permission_view_id
         JOIN ab_permission AS permission
           ON permission.id = permission_view.permission_id
         JOIN ab_view_menu AS view_menu
           ON view_menu.id = permission_view.view_menu_id
         WHERE role.name = 'TwinBIControl'
           AND (permission.name, view_menu.name) IN (
             ('can_read', 'Database'),
             ('can_write', 'Database'),
             ('can_read', 'Dataset'),
             ('can_write', 'Dataset'),
             ('can_read', 'SecurityRestApi'),
             ('can_list_roles', 'RoleRestAPI'),
             ('can_get', 'Role'),
             ('can_list_role_permissions', 'Role'),
             ('can_add_role_permissions', 'Role'),
             ('can_get', 'PermissionViewMenu')
           ))
")
[ "$control_access" = "1:10" ]

alpha_roles=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "
    SELECT role.name
    FROM ab_user AS app_user
    JOIN ab_user_role AS user_role ON user_role.user_id = app_user.id
    JOIN ab_role AS role ON role.id = user_role.role_id
    WHERE app_user.username = 'twinbi_local_alpha' AND app_user.active
")
[ "$alpha_roles" = TwinBIAlphaAnalyst ]
beta_roles=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "
    SELECT role.name
    FROM ab_user AS app_user
    JOIN ab_user_role AS user_role ON user_role.user_id = app_user.id
    JOIN ab_role AS role ON role.id = user_role.role_id
    WHERE app_user.username = 'twinbi_local_beta' AND app_user.active
")
[ "$beta_roles" = TwinBIUnassigned ]
legacy_remote_users=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "
    SELECT count(*)
    FROM ab_user AS app_user
    LEFT JOIN ab_user_role AS user_role ON user_role.user_id = app_user.id
    WHERE app_user.username IN ('user_alpha', 'user_beta')
      AND (app_user.active OR user_role.role_id IS NOT NULL)
")
[ "$legacy_remote_users" = 0 ]
query_principals=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "
    SELECT count(*)
    FROM ab_user AS app_user
    JOIN ab_user_role AS user_role ON user_role.user_id = app_user.id
    JOIN ab_role AS role ON role.id = user_role.role_id
    WHERE app_user.active AND (
      (app_user.username = 'twinbi_ws_alpha_query' AND role.name = 'TwinBIAlphaAnalyst')
      OR (app_user.username = 'twinbi_ws_beta_query' AND role.name = 'TwinBIUnassigned')
    )
")
[ "$query_principals" = 2 ]
public_permissions=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "
    SELECT count(*)
    FROM ab_role AS role
    JOIN ab_permission_view_role AS role_permission ON role_permission.role_id = role.id
    WHERE role.name = 'Public'
")
[ "$public_permissions" = 0 ]
alpha_datasource_permissions=$(compose exec -T app-db psql -U twinbi -d twinbi_superset -Atqc "
    SELECT count(*)
    FROM ab_role AS role
    JOIN ab_permission_view_role AS role_permission ON role_permission.role_id = role.id
    JOIN ab_permission_view AS permission_view ON permission_view.id = role_permission.permission_view_id
    JOIN ab_permission AS permission ON permission.id = permission_view.permission_id
    WHERE role.name = 'TwinBIAlphaAnalyst'
      AND permission.name = 'datasource_access'
")
[ "$alpha_datasource_permissions" -ge 1 ]

manifest_tmp="$manifest_file.tmp"
printf '%s\n' "$manifest" > "$manifest_tmp"
mv "$manifest_tmp" "$manifest_file"

if [ "${1:-}" = "--demo" ]; then
    printf 'Open http://localhost:%s/chat/?lang=en&chat_mode=resolver\n' "$web_port"
    exit 0
fi

python3 "$root/scripts/validate-m5-1" "http://localhost:$web_port"
python3 "$root/scripts/validate-m5-3" "http://localhost:$web_port"

printf '%s\n' "$manifest" | python3 "$root/scripts/validate-m1-3" "http://localhost:$web_port"
printf '%s\n' "$manifest" | python3 "$root/scripts/validate-m1-4" "http://localhost:$web_port"
printf '%s\n' "$manifest" | python3 "$root/scripts/validate-m1-5" "http://localhost:$web_port"
printf '%s\n' "$manifest" | python3 "$root/scripts/validate-m1-6" "http://localhost:$web_port"
compose exec -T api python validate_m2_1.py
compose exec -T api python validate_m2_2.py
compose exec -T api python validate_m2_3.py
compose exec -T api python validate_m2_4.py
importer_id=$(compose ps -q importer)
[ "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$importer_id")" = none ]
[ "$(docker inspect -f '{{.Config.User}}' "$importer_id")" = "65532:65532" ]
[ "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "$importer_id")" = true ]
[ "$(docker inspect -f '{{.HostConfig.Privileged}}' "$importer_id")" = false ]
[ "$(docker inspect -f '{{.HostConfig.PidsLimit}}' "$importer_id")" = 64 ]
[ "$(docker inspect -f '{{.HostConfig.Memory}}' "$importer_id")" = 268435456 ]
[ "$(docker inspect -f '{{.HostConfig.NanoCpus}}' "$importer_id")" = 1000000000 ]
docker inspect -f '{{json .HostConfig.CapDrop}}' "$importer_id" | grep -Fq 'ALL'
docker inspect -f '{{json .HostConfig.SecurityOpt}}' "$importer_id" | grep -Fq 'no-new-privileges'
! docker inspect -f '{{json .HostConfig.SecurityOpt}}' "$importer_id" | grep -Fq 'seccomp=unconfined'
! docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$importer_id" | grep -Eq 'PASSWORD|SECRET|TOKEN'
! docker inspect -f '{{range .Mounts}}{{println .Destination}}{{end}}' "$importer_id" | grep -Fq docker.sock
compose exec -T importer cp /app/tiny.parquet /exchange/m2_5_fixture.parquet
compose exec -T api python validate_m2_5.py
compose exec -T importer python validate_m2_6_worker.py
compose exec -T api python validate_m2_6.py
compose exec -T importer python validate_m2_6_worker.py
compose exec -T api python validate_m2_7.py
compose exec -T api python validate_m3_1.py
compose exec -T api python validate_m3_2.py
compose exec -T api python validate_m3_3.py
compose exec -T api python validate_m3_4.py
compose exec -T api python validate_m4_2.py
"$root/scripts/validate-odoo19-cost-connection"
"$root/scripts/validate-cost-context"
"$root/scripts/validate-mcp-functions"
"$root/scripts/validate-workflow-runner"
"$root/scripts/validate-workflow-editor"
"$root/scripts/validate-workflow-chat"
"$root/scripts/validate-analysis-evidence"
"$root/scripts/validate-evidence-retrieval"
"$root/scripts/validate-context-resolver"

echo "M2.1-M5.3 source onboarding, workflow, Agent, Odoo mapping, and localhost session smoke passed"
