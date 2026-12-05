# Secrets resource interface (version 1)

Packages declare `needs: [{ kind: secrets, version: 1, namespace: <ns>, bind_env: { url, token } }]`.
The installer binds `url` and `token` on the consumer containers. `token` is delivered as a value in
the package env file (same as PostgreSQL passwords and S3 keys). `keystonectl` verifies bindings with
`secrets_probe`.

## Parameters

| Parameter | Format | Notes |
|---|---|---|
| `url` | `http(s)://host[:port][/path]` without a `/v1` suffix | Keystone: `<backend>/api/secrets` |
| `token` | `sst_<id>_<secret>` | Secret; value in env, not a path |

## Provider promises

Protocol v1: `GET /v1/health` with a valid Bearer token; `GET /healthz` without a token. Each consumer
receives a token with `use,read-meta,bind,write` on `needs[].namespace` only. Token name matches the
gateway registry entry name (`aud` on human assertions).

## Consumer obligations

Do not log the token. Use the service root URL without `/v1`. Forward gateway assertions unchanged.

## Catalog provider (`kind: resource`)

`provides: { kind: secrets, version: 1, container: server }` with `provision.per_consumer: token` and
no `admin_env`. `provision.sh` receives `--consumer`, `--secret-file`, `--name` (registry entry), and
`--namespace`. Provider data volumes are mounted read-write into the provision container. The script
issues `keystone-secrets tokens issue … --out` and prints
`{"interface":"secrets/v1","url":"…","token_file":"…"}`; `keystonectl` sets `url` to
`http://<package>-<role>:<port>`.

## External secrets service

`KEYSTONE_SETUP_RESOURCE_SECRETS=external`, `KEYSTONE_SETUP_SECRETS_URL`,
`KEYSTONE_SETUP_SECRETS_TOKEN_FILE`, and per-package `KEYSTONE_SETUP_SERVICE_<PKG>_SECRETS_TOKEN_FILE`.
The operator or deployment supplies the token file; `keystonectl` does not fetch tokens from external
systems.

## Optional need

When `optional: true` and the operator gave no `KEYSTONE_SETUP_RESOURCE_SECRETS`, the package installs
without `url`/`token` and emits `optional_resource_skipped`. When a shared resource appears later,
`optional_resource_now_bound` warns that local accounts are not migrated.

## Interface versioning

Only `version: 1` is supported.

## Probe

`probe_secrets(SecretsParams(url, token))` calls `GET <url>/v1/health` with the Bearer token. Exit
codes: `0` ready, `1` refused or unhealthy, `2` missing/invalid parameters, `3` unreachable.