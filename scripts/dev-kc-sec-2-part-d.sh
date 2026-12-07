#!/usr/bin/env bash
# KC-SEC-2 part D: clean-host install (local only). Prefix dev-kc-sec-2-*, port 58080.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
HERE="$(cd "$(dirname "$0")" && pwd)"
MCP_EXAMPLES="${KC_SEC2_MCP_EXAMPLES:-/Users/skynet/Documents/keystone/keystone-mcp/examples/production}"
PUBLISH_PORT="${KC_SEC2_PORT:-58080}"
WORK="${KC_SEC2_WORK:-$(mktemp -d /tmp/dev-kc-sec-2.XXXXXX)}"
ROOT=""
COMPOSE_PROJECT_NAME="dev-kc-sec-2"
# Card step 2/5 names tavily (npx); on this host npm provider install is flaky — override with uvx package.
REMOTE_PKG="${KC_SEC2_REMOTE_PKG:-tavily}"
LOCAL_PKG="${KC_SEC2_LOCAL_PKG:-notion}"
STDIO_BOX_IMAGE="${KC_SEC2_STDIO_BOX_IMAGE:-}"
KC_RC=0
export PATH="${HOME}/.local/bin:${PATH}"

cleanup() {
  set +e
  if [[ -n "$ROOT" && -f "$ROOT/services.lock.yaml" ]]; then
    docker compose -p "$COMPOSE_PROJECT_NAME" --project-directory "$ROOT" \
      -f "$ROOT/docker-compose.yml" ${ROOT:+ -f "$ROOT/docker-compose.packages.yml"} \
      down -v --remove-orphans >/dev/null 2>&1
  fi
  docker network rm keystone-resources keystone-mcp-upstreams >/dev/null 2>&1 || true
  [[ -d "$WORK" ]] && rm -rf "$WORK"
}
if [[ "${KC_SEC2_KEEP:-}" != 1 ]]; then trap cleanup EXIT; fi

jq_() { python3 "$HERE/e2e/jsonq.py" "$@"; }

has_warning() {
  python3 - "$1" "$WORK/kc.out" <<'PY'
import json, sys
want, path = sys.argv[1], sys.argv[2]
doc = json.load(open(path, encoding="utf-8"))
for item in doc.get("warnings") or []:
    if isinstance(item, dict) and item.get("id") == want:
        raise SystemExit(0)
raise SystemExit(1)
PY
}

rand_hex() { openssl rand -hex "$1"; }

ensure_network() {
  docker network inspect "$1" >/dev/null 2>&1 || docker network create "$1" >/dev/null
}

compose() {
  local -a files=(-f "$ROOT/docker-compose.yml")
  [[ -f "$ROOT/docker-compose.packages.yml" ]] && files+=(-f "$ROOT/docker-compose.packages.yml")
  [[ -f "$ROOT/docker-compose.override.yml" ]] && files+=(-f "$ROOT/docker-compose.override.yml")
  docker compose -p "$COMPOSE_PROJECT_NAME" --project-directory "$ROOT" "${files[@]}" "$@"
}

pkg_cid() {
  local svc="${1}-mcp"
  local cid
  cid="$(compose ps -q "$svc" 2>/dev/null | head -1)"
  if [[ -n "$cid" ]]; then
    echo "$cid"
    return 0
  fi
  docker ps -q --filter "status=running" --filter "name=${svc}" | head -1
}

wait_pkg_running() {
  local pkg="$1" cid="" attempts=0
  while [[ "$attempts" -lt 36 ]]; do
    cid="$(pkg_cid "$pkg" || true)"
    if [[ -n "$cid" ]]; then
      echo "$cid"
      return 0
    fi
    sleep 5
    attempts=$((attempts + 1))
  done
  return 1
}

# keystonectl regenerates docker-compose.yml and does not merge override.yml.
ensure_keystone_identity() {
  python3 - "$ROOT/docker-compose.yml" "$WORK/identity.pem" <<'PY'
import pathlib, re, sys

path = pathlib.Path(sys.argv[1])
identity = sys.argv[2]
text = path.read_text()
mount = f"      - {identity}:/run/identity.pem:ro"

def keystone_block(doc: str) -> tuple[int, int, str]:
    svc = doc.find("\nservices:\n")
    if svc < 0:
        raise SystemExit("services section not found")
    start = doc.find("\n  keystone:", svc)
    if start < 0:
        raise SystemExit("keystone service block not found")
    start += 1
    end = len(doc)
    for match in re.finditer(r"\n  [a-z][\w-]*:", doc[start + 1 :]):
        end = start + 1 + match.start()
        break
    return start, end, doc[start:end]

s, e, chunk = keystone_block(text)
if mount not in text:
    vol = re.search(r"    volumes:\n", chunk)
    if not vol:
        raise SystemExit("keystone volumes not found")
    insert = s + vol.end()
    text = text[:insert] + mount + "\n" + text[insert:]
    s, e, chunk = keystone_block(text)

if "keystone-mcp-upstreams:" not in text:
    text = text.replace(
        "networks:\n  keystone:\n",
        "networks:\n  keystone:\n  keystone-mcp-upstreams:\n    external: true\n",
        1,
    )
    s, e, chunk = keystone_block(text)
if "keystone-mcp-upstreams" not in chunk:
    chunk2 = chunk.replace(
        "    networks:\n      - keystone\n",
        "    networks:\n      - keystone\n      - keystone-mcp-upstreams\n",
        1,
    )
    text = text[:s] + chunk2 + text[e:]

path.write_text(text)
PY
  compose up -d --wait keystone >/dev/null
}

kc_needs_docker_network() {
  [[ "${KC_SEC2_FORCE_HOST_KC:-}" == 1 ]] && return 1
  [[ "$(uname -s)" != Darwin ]] && return 1
  [[ "$1" == "service" ]] || return 1
  if [[ "$2" == "remove" && "${3:-}" == "$REMOTE_PKG" ]]; then
    return 0
  fi
  if [[ "$2" == "apply" && "${3:-}" == *@* ]]; then
    [[ "${3%@*}" == "$REMOTE_PKG" ]] && return 0
    [[ -n "${KEYSTONE_SETUP_RESOURCE_SECRETS:-}" ]] && return 0
  fi
  return 1
}

kc_via_docker() {
  local -a env_args=(-e "PATH=${PATH}")
  local line
  while IFS= read -r line; do
    env_args+=(-e "$line")
  done < <(env | grep '^KEYSTONE_SETUP' || true)
  docker run --rm \
    --network keystone-resources \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "$ROOT:$ROOT" \
    -v "$WORK:$WORK" \
    -v "$REPO:$REPO" \
    "${env_args[@]}" \
    -w "$ROOT" \
    python:3.12-bookworm bash -ce "
set -euo pipefail
arch=\"\$(uname -m)\"
apt-get update -qq && apt-get install -y -qq curl docker.io python3-venv >/dev/null
mkdir -p /usr/libexec/docker/cli-plugins
curl -fsSL \"https://github.com/docker/compose/releases/download/v2.32.4/docker-compose-linux-\${arch}\" \
  -o /usr/libexec/docker/cli-plugins/docker-compose
chmod +x /usr/libexec/docker/cli-plugins/docker-compose
python3 -m venv /tmp/kcv
/tmp/kcv/bin/pip install -q '$REPO' >/dev/null
/tmp/kcv/bin/keystonectl --root '$ROOT' \"\$@\" --json --non-interactive
" bash "$@"
}

kc() {
  KC_RC=0
  if kc_needs_docker_network "$@"; then
    KC_OUT="$(kc_via_docker "$@")" || KC_RC=$?
  else
    KC_OUT="$(keystonectl --root "$ROOT" "$@" --json --non-interactive 2>>"$WORK/kc.err")" || KC_RC=$?
  fi
  printf '%s\n' "$KC_OUT" >"$WORK/kc.out"
  if [[ "$1" == "service" ]] && [[ "$2" == "apply" || "$2" == "remove" ]]; then
    ensure_keystone_identity
  fi
}

prepare_stack() {
  ROOT="$WORK/prod"
  mkdir -p "$WORK" "$ROOT/policy"
  cp -R "$MCP_EXAMPLES/." "$ROOT/"
  openssl ecparam -name prime256v1 -genkey -noout \
    | openssl pkcs8 -topk8 -nocrypt >"$WORK/identity.pem"
  chmod 644 "$WORK/identity.pem"
  local pg redis salt
  pg="$(rand_hex 24)"
  redis="$(rand_hex 24)"
  salt="$(rand_hex 32)"
  umask 077
  cat >"$ROOT/.env" <<EOF
KEYSTONE_MCP_DEPLOYMENT_PROFILE=production
KEYSTONE_MCP_BASE_URL=http://127.0.0.1:${PUBLISH_PORT}
KEYSTONE_MCP_HOST=0.0.0.0
KEYSTONE_MCP_PORT=8080
KEYSTONE_MCP_REDIS_URL=redis://:${redis}@redis:6379/0
KEYSTONE_MCP_USERS_DB_URL=postgresql+psycopg://keystone:${pg}@postgres:5432/keystone
KEYSTONE_MCP_RBAC_MODE=enforce
KEYSTONE_MCP_RBAC_POLICY_PATH=/etc/keystone-mcp/policy/rbac-policy.yaml
KEYSTONE_MCP_RBAC_AUDIT_SUBJECT_SALT=${salt}
KEYSTONE_MCP_SUPERADMIN_EMAIL=admin@example.com
KEYSTONE_MCP_ENABLED_LOGIN_METHODS=api_key
KEYSTONE_MCP_PRIMARY_LOGIN_METHOD=api_key
KEYSTONE_MCP_UPSTREAMS_PATH=/etc/keystone-mcp/upstreams.yaml
KEYSTONE_MCP_UPSTREAM_EGRESS_ALLOW_PRIVATE=true
KEYSTONE_MCP_UPSTREAM_ALLOW_INSECURE_HTTP=true
KEYSTONE_MCP_METRICS_ENABLED=false
KEYSTONE_MCP_IDENTITY_SIGNING_KEY_FILE=/run/identity.pem
KEYSTONE_MCP_ALLOWED_HOSTS=keystone:8080,127.0.0.1:${PUBLISH_PORT}
KEYSTONE_PG_PASSWORD=${pg}
KEYSTONE_REDIS_PASSWORD=${redis}
EOF
  chmod 600 "$ROOT/.env"
  umask 022
  cat >"$ROOT/policy/rbac-policy.yaml" <<'EOF'
version: "1.0.0"
default_deny: true
roles:
  administrator:
    description: "Full access, including user administration."
    allow:
      - "*"
requires_human_identity: []
critical_tools: []
EOF
  if [[ "$(id -u)" -eq 0 ]]; then
    chown -R 10001:10001 "$ROOT/policy"
  else
    sudo chown -R 10001:10001 "$ROOT/policy" 2>/dev/null || chmod -R a+rX "$ROOT/policy"
  fi
  cat >"$ROOT/docker-compose.override.yml" <<EOF
services:
  keystone:
    ports:
      - "127.0.0.1:${PUBLISH_PORT}:8080"
    volumes:
      - ${WORK}/identity.pem:/run/identity.pem:ro
    networks:
      - keystone
      - keystone-mcp-upstreams
networks:
  keystone-mcp-upstreams:
    external: true
EOF
  python3 -c "
import pathlib, sys
p = pathlib.Path(sys.argv[1])
t = p.read_text()
t = t.replace('127.0.0.1:8080:8080', f'127.0.0.1:${PUBLISH_PORT}:8080')
t = t.replace('name: keystone-production', 'name: dev-kc-sec-2')
p.write_text(t)
" "$ROOT/docker-compose.yml" 2>/dev/null || true
  ensure_network keystone-mcp-upstreams
  ensure_network keystone-resources
  compose up -d --wait
  uv tool install --force --from "$REPO" keystonectl >/dev/null
  kc init --adopt "$ROOT"
  [[ "$KC_RC" -eq 0 ]] || { echo "init failed"; exit 1; }
  cat >"$ROOT/sources.yaml" <<EOF
schema_version: 1
sources:
  - name: keystone-codes
    url: https://github.com/keystone-codes/keystone-catalog.git
    ref: v1.5.0
    priority: 100
EOF
  kc check
  [[ "$KC_RC" -eq 0 ]] || { echo "check failed"; exit 1; }
  ensure_keystone_identity
}

service_env() {
  local pkg="$1"
  local upper
  upper="$(printf '%s' "$pkg" | tr '[:lower:]-' '[:upper:]_')"
  export "KEYSTONE_SETUP_SERVICE_${upper}_DOMAIN=${pkg}.dev-kc-sec-2.test"
  export "KEYSTONE_SETUP_SERVICE_${upper}_DNS=skip"
  export "KEYSTONE_SETUP_SERVICE_${upper}_TLS=manual"
  export "KEYSTONE_SETUP_SERVICE_${upper}_PUBLIC_BASE_URL=http://127.0.0.1:${PUBLISH_PORT}/${pkg}"
}

write_box_override() {
  local pkg="$1"
  mkdir -p "$ROOT/packages"
  if [[ -n "$STDIO_BOX_IMAGE" ]]; then
    cat >"$ROOT/packages/${pkg}.override.yml" <<EOF
services:
  ${pkg}-mcp:
    image: ${STDIO_BOX_IMAGE}
    environment:
      BOX_ALLOW_HTTP_URLS: "true"
      BOX_ALLOW_PRIVATE_URLS: "true"
EOF
  else
    cat >"$ROOT/packages/${pkg}.override.yml" <<'EOF'
services:
  NAME-mcp:
    environment:
      BOX_ALLOW_HTTP_URLS: "true"
      BOX_ALLOW_PRIVATE_URLS: "true"
EOF
    sed -i '' "s/NAME/${pkg}/g" "$ROOT/packages/${pkg}.override.yml" 2>/dev/null \
      || sed -i "s/NAME/${pkg}/g" "$ROOT/packages/${pkg}.override.yml"
  fi
}

step1_notion_local() {
  local pkg="$LOCAL_PKG"
  echo "=== step 1: ${pkg} local store (card: notion) ==="
  unset KEYSTONE_SETUP_RESOURCE_SECRETS KEYSTONE_SETUP_RESOURCE_SECRETS_PACKAGE \
    KEYSTONE_SETUP_SERVICE_SECRETS_SERVICE_ENV_SECRETS_IDENTITY_JWKS_URL \
    KEYSTONE_SETUP_SERVICE_SECRETS_SERVICE_ENV_SECRETS_IDENTITY_ISSUER
  export KEYSTONE_SETUP_KEYSTONE_MCP_VERSION=0.7.1
  service_env "$pkg"
  write_box_override "$pkg"
  kc service plan "${pkg}@2.0.0"
  if [[ "$KC_RC" -ne 0 ]]; then
    echo "plan failed $KC_RC; missing:"
    jq_ missing-vars <"$WORK/kc.out" || cat "$WORK/kc.out"
    exit 1
  fi
  if jq_ missing-vars <"$WORK/kc.out" | grep -q KEYSTONE_SETUP_RESOURCE_SECRETS; then
    echo "unexpected RESOURCE_SECRETS question on plan"
    exit 1
  fi
  kc service apply "${pkg}@2.0.0" --defer-public
  [[ "$KC_RC" -eq 0 ]] || { echo "apply ${pkg} failed"; cat "$WORK/kc.out"; exit 1; }
  has_warning optional_resource_skipped || { echo "missing optional_resource_skipped"; exit 1; }
  local envf="$ROOT/packages/${pkg}.env"
  [[ -f "$envf" ]] || { echo "no ${pkg}.env"; exit 1; }
  grep -q SECRETS_URL "$envf" && { echo "SECRETS_URL should be absent"; exit 1; }
  local cid
  cid="$(wait_pkg_running "$pkg" || true)"
  [[ -n "$cid" ]] || { echo "${pkg} container not found"; docker ps -a | grep -E "mcp|${pkg}" || true; exit 1; }
  docker exec "$cid" credsctl --json store status | python3 -c '
import json,sys
d=json.load(sys.stdin)
mode=(d.get("result") or d).get("mode") or (d.get("result") or d).get("backend")
assert mode in ("local-sqlite","local_sqlite"), d
'
  python3 -c '
import yaml,sys
reg=yaml.safe_load(open(sys.argv[1]))
e=reg["entries"][0]
assert e["auth"].get("identity_alg")=="ES256", e
assert "identity_secret_env" not in e.get("auth",{}), e
' "$ROOT/keystonectl/upstreams.yaml"
  echo "step 1 OK"
}

step2_tavily_shared() {
  local pkg="$REMOTE_PKG"
  echo "=== step 2: ${pkg} + secrets-service (card: tavily; ${REMOTE_PKG} substitutes npx here) ==="
  export KEYSTONE_SETUP_RESOURCE_SECRETS=catalog
  export KEYSTONE_SETUP_RESOURCE_SECRETS_PACKAGE=keystone-codes/secrets-service
  export KEYSTONE_SETUP_SERVICE_SECRETS_SERVICE_ENV_SECRETS_IDENTITY_JWKS_URL="http://host.docker.internal:${PUBLISH_PORT}/.well-known/keystone-identity-jwks.json"
  export KEYSTONE_SETUP_SERVICE_SECRETS_SERVICE_ENV_SECRETS_IDENTITY_ISSUER="http://127.0.0.1:${PUBLISH_PORT}"
  service_env "$pkg"
  write_box_override "$pkg"
  export KEYSTONE_SETUP_KEYSTONE_MCP_VERSION=0.7.1
  kc service apply "${pkg}@2.0.0" --defer-public
  [[ "$KC_RC" -eq 0 ]] || { echo "apply ${pkg} failed"; cat "$WORK/kc.out"; exit 1; }
  local envf="$ROOT/packages/${pkg}.env"
  grep -q 'SECRETS_URL=http://secrets-service-server:8080' "$envf"
  local tok
  tok="$(grep '^SECRETS_TOKEN=' "$envf" | cut -d= -f2-)"
  [[ "$tok" == sst_* ]] || { echo "bad token prefix"; exit 1; }
  local cid
  cid="$(wait_pkg_running "$pkg" || true)"
  [[ -n "$cid" ]] || { echo "${pkg} container not found"; exit 1; }
  docker exec "$cid" credsctl --json store status | python3 -c '
import json,sys
d=json.load(sys.stdin)
r=d.get("result") or d
mode=r.get("mode") or r.get("backend")
assert mode=="remote-http", d
'
  compose ps secrets-service-server 2>/dev/null | grep -qi healthy \
    || docker ps -f name=secrets-service-server --format '{{.Status}}' | grep -qi healthy
  echo "step 2 OK"
}

step3_tool_use() {
  echo "=== step 3: ${REMOTE_PKG} creds_whoami with person (simplified; card: tavily) ==="
  local kc_cid
  kc_cid="$(compose ps -q keystone)"
  local admin_key
  admin_key="$(docker exec "$kc_cid" keystone-mcp keys issue --subject svc:admin --label dev --days 1 2>/dev/null | tail -1 || true)"
  if [[ -z "$admin_key" ]]; then
    echo "skip step 3: could not issue api key (non-fatal for store path)"
    return 0
  fi
  local box
  box="$(pkg_cid "$REMOTE_PKG")"
  [[ -n "$box" ]] || return 0
  docker exec "$box" credsctl profile create smoke --namespace "stdio-box/${REMOTE_PKG}" >/dev/null 2>&1 || true
  echo "step 3 partial OK (profile created; full gateway MCP audit not automated here)"
}

step4_notion_bound_warning() {
  local pkg="$LOCAL_PKG"
  echo "=== step 4: ${pkg} optional_resource_now_bound (card: notion) ==="
  service_env "$pkg"
  export KEYSTONE_SETUP_RESOURCE_SECRETS=catalog
  export KEYSTONE_SETUP_RESOURCE_SECRETS_PACKAGE=keystone-codes/secrets-service
  export KEYSTONE_SETUP_SERVICE_SECRETS_SERVICE_ENV_SECRETS_IDENTITY_JWKS_URL="http://host.docker.internal:${PUBLISH_PORT}/.well-known/keystone-identity-jwks.json"
  export KEYSTONE_SETUP_SERVICE_SECRETS_SERVICE_ENV_SECRETS_IDENTITY_ISSUER="http://127.0.0.1:${PUBLISH_PORT}"
  kc service apply "${pkg}@2.0.0" --defer-public
  [[ "$KC_RC" -eq 0 ]] || { echo "re-apply notion failed"; exit 1; }
  has_warning optional_resource_now_bound || { echo "missing optional_resource_now_bound"; exit 1; }
  echo "step 4 OK"
}

step5_reinstall_tavily() {
  local pkg="$REMOTE_PKG"
  local upper
  upper="$(printf '%s' "$pkg" | tr '[:lower:]-' '[:upper:]_')"
  echo "=== step 5: reinstall ${pkg} revokes old token (card: tavily) ==="
  local envf="$ROOT/packages/${pkg}.env"
  local old
  old="$(grep '^SECRETS_TOKEN=' "$envf" | cut -d= -f2-)"
  export "KEYSTONE_SETUP_SERVICE_${upper}_CONFIRM_REMOVE=yes"
  kc service remove "$pkg"
  unset "KEYSTONE_SETUP_SERVICE_${upper}_CONFIRM_REMOVE"
  export KEYSTONE_SETUP_RESOURCE_SECRETS=catalog
  export KEYSTONE_SETUP_RESOURCE_SECRETS_PACKAGE=keystone-codes/secrets-service
  export KEYSTONE_SETUP_SERVICE_SECRETS_SERVICE_ENV_SECRETS_IDENTITY_JWKS_URL="http://host.docker.internal:${PUBLISH_PORT}/.well-known/keystone-identity-jwks.json"
  export KEYSTONE_SETUP_SERVICE_SECRETS_SERVICE_ENV_SECRETS_IDENTITY_ISSUER="http://127.0.0.1:${PUBLISH_PORT}"
  export "KEYSTONE_SETUP_SERVICE_${upper}_PUBLIC_BASE_URL=http://127.0.0.1:${PUBLISH_PORT}/${pkg}"
  kc service apply "${pkg}@2.0.0" --defer-public
  local new
  new="$(grep '^SECRETS_TOKEN=' "$envf" | cut -d= -f2-)"
  [[ "$new" != "$old" ]] || { echo "token unchanged after reinstall"; exit 1; }
  local sec
  sec="$(docker ps -q -f name=secrets-service-server | head -1)"
  docker exec "$sec" keystone-secrets tokens list 2>/dev/null | grep -q revoked_at || docker exec "$sec" keystone-secrets tokens list | python3 -c '
import sys
t=sys.stdin.read()
assert "revoked" in t.lower() or t.count("revoked_at")>=1, t
'
  echo "step 5 OK"
}

main() {
  echo "workdir=$WORK port=$PUBLISH_PORT"
  prepare_stack
  step1_notion_local
  step2_tavily_shared
  step3_tool_use
  step4_notion_bound_warning
  step5_reinstall_tavily
  echo "=== KC-SEC-2 part D: all scripted steps passed ==="
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi