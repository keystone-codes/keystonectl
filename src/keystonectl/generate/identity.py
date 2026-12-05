"""ES256 identity: where the package reads the gateway JWKS, and the checks before install."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from keystonectl.errors import ERRORS
from keystonectl.generate.docker import JWKS_PROBE_CODE, UPSTREAMS_NETWORK, run
from keystonectl.layout import keystone_environment
from keystonectl.plan import Context
from keystonectl.sources import Resolution

JWKS_PATH = "/.well-known/keystone-identity-jwks.json"
_SIGNING_KEY = "KEYSTONE_MCP_IDENTITY_SIGNING_KEY"
_SIGNING_KEY_FILE = "KEYSTONE_MCP_IDENTITY_SIGNING_KEY_FILE"


@dataclass(frozen=True)
class Es256Target:
    jwks_url: str
    issuer: str
    host: str


def identity_alg(manifest: Mapping[str, Any]) -> str:
    """``ES256`` when the manifest says so. Anything else, including a missing ``alg``, is HS256."""

    identity = manifest.get("identity")
    if isinstance(identity, dict) and identity.get("alg") == "ES256":
        return "ES256"
    return "HS256"


def es256_target(ctx: Context) -> Es256Target | Resolution:
    """JWKS URL on the upstream network, and the issuer the package must expect."""

    layout = _layout(ctx)
    values = _values(ctx)
    raw = values.get("KEYSTONE_MCP_BASE_URL", "")
    issuer = _issuer(raw if isinstance(raw, str) else "")
    if issuer is None:
        return _problem("identity_issuer_unknown")
    service = str(layout.get("keystone_service") or "")
    return Es256Target(
        jwks_url=_jwks_url(service, _port(values)),
        issuer=issuer,
        host=service,
    )


def es256_static_problem(ctx: Context) -> Resolution | None:
    """Refuse when the gateway cannot publish a JWKS the package is allowed to fetch. No Docker."""

    layout = _layout(ctx)
    values = _values(ctx)
    env_file = _env_file(layout)
    if not (_present(values, _SIGNING_KEY) or _present(values, _SIGNING_KEY_FILE)):
        return _problem("identity_signing_key_missing", hint=_signing_hint(env_file))
    service = str(layout.get("keystone_service") or "")
    port = _port(values)
    base = values.get("KEYSTONE_MCP_BASE_URL", "")
    allowed = values.get("KEYSTONE_MCP_ALLOWED_HOSTS", "")
    if not _host_allowed(
        service,
        port,
        allowed if isinstance(allowed, str) else "",
        base if isinstance(base, str) else "",
    ):
        return _problem(
            "identity_jwks_unreachable",
            hint=_hosts_hint(service, env_file, _jwks_url(service, port)),
        )
    return None


def es256_live_problem(ctx: Context, target: Es256Target) -> Resolution | None:
    """Probe the JWKS from a one-shot container on the upstream network."""

    layout = _layout(ctx)
    network = layout.get("upstreams_network")
    network_name = UPSTREAMS_NETWORK
    if isinstance(network, dict) and isinstance(network.get("name"), str) and network["name"]:
        network_name = str(network["name"])
    image = str(layout.get("keystone_image") or "")
    result = run(
        ctx.runner,
        [
            "docker",
            "run",
            "--rm",
            "--network",
            network_name,
            "--entrypoint",
            "python",
            image,
            "-c",
            JWKS_PROBE_CODE,
            target.jwks_url,
        ],
    )
    line = ctx.secrets.redact(_probe_line(result.stdout, result.stderr))
    if line.startswith("keys:"):
        count = line.split(":", 1)[1].strip()
        if count.isdigit() and int(count) > 0:
            return None
        if count == "0":
            return _problem("identity_signing_key_missing", hint=_signing_hint(_env_file(layout)))
    if line.startswith("status:421"):
        return _problem(
            "identity_jwks_unreachable",
            hint=_hosts_hint(target.host, _env_file(layout), target.jwks_url),
        )
    return _problem("identity_jwks_unreachable", message=line)


def _layout(ctx: Context) -> Mapping[str, Any]:
    layout = ctx.lock.get("layout")
    if isinstance(layout, dict):
        return layout
    return {}


def _values(ctx: Context) -> dict[str, str]:
    return keystone_environment(ctx.root, _layout(ctx), ctx.environ)


def _env_file(layout: Mapping[str, Any]) -> str:
    name = layout.get("env_file")
    if isinstance(name, str) and name.strip():
        return name
    return ".env"


def _present(values: Mapping[str, str], name: str) -> bool:
    raw = values.get(name)
    return isinstance(raw, str) and bool(raw.strip())


def _port(values: Mapping[str, str]) -> str:
    raw = values.get("KEYSTONE_MCP_PORT", "")
    text = raw.strip() if isinstance(raw, str) else ""
    return text or "8080"


def _issuer(value: str) -> str | None:
    text = value.strip()
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return text.rstrip("/")


def _jwks_url(service: str, port: str) -> str:
    return f"http://{service}:{port}{JWKS_PATH}"


def _host_allowed(service: str, port: str, allowed: str, base_url: str) -> bool:
    items = [part.strip() for part in allowed.split(",") if part.strip()]
    if service and (service in items or f"{service}:{port}" in items):
        return True
    host = urlsplit(base_url.strip()).hostname
    return bool(service) and host == service


def _signing_hint(env_file: str) -> str:
    return (
        "Set KEYSTONE_MCP_IDENTITY_SIGNING_KEY (EC P-256 PEM: "
        "openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt) "
        f"in {env_file} and restart keystone-mcp. Without it keystone-mcp publishes no JWKS "
        "and the package refuses every call."
    )


def _hosts_hint(service: str, env_file: str, jwks_url: str) -> str:
    return (
        f"Add {service} to KEYSTONE_MCP_ALLOWED_HOSTS in {env_file} and restart keystone-mcp: "
        f"the package fetches the JWKS at {jwks_url}, and keystone-mcp answers 421 to an unknown Host."
    )


def _problem(error_id: str, *, message: str | None = None, hint: str | None = None) -> Resolution:
    spec = ERRORS[error_id]
    return Resolution(
        error_id=error_id,
        message=message or spec.title,
        hint=hint or spec.action,
    )


def _probe_line(stdout: str, stderr: str) -> str:
    for raw in f"{stdout}\n{stderr}".splitlines():
        text = raw.strip()
        if text.startswith(("keys:", "status:", "error:")):
            return text
    text = (stdout or stderr).strip()
    return text or "error:JWKS probe failed"
