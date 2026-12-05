"""Secrets/v1 resource probe using httpx."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

PARAM_NAMES = ("url", "token")

_URL_RE = re.compile(
    r"^https?://[A-Za-z0-9._:-]+(?::[0-9]{1,5})?(/[A-Za-z0-9._~:/?#[\]@!$&'()*+,;=-]*)?$"
)
_TOKEN_RE = re.compile(r"^sst_\S+$")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SecretsParams:
    url: str
    token: str = field(repr=False)


@dataclass
class ProbeError:
    code: str
    message: str
    retryable: bool = False


@dataclass
class SecretsProbeReport:
    ok: bool
    exit_code: int
    url: str
    checks: dict[str, str]
    warnings: list[str]
    error: ProbeError | None
    missing: list[str]
    backend: str | None = None
    schema_version: int | None = None
    library_version: str | None = None
    checked_via: str | None = None

    def to_json_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "url": self.url,
            "checks": self.checks,
            "warnings": self.warnings,
            "error": None if self.error is None else asdict(self.error),
            "missing": self.missing,
        }
        if self.backend is not None:
            data["backend"] = self.backend
        if self.schema_version is not None:
            data["schema_version"] = self.schema_version
        if self.library_version is not None:
            data["library_version"] = self.library_version
        if self.checked_via is not None:
            data["checked_via"] = self.checked_via
        return data


def _invalid_url(url: str) -> bool:
    cleaned = url.rstrip("/")
    if cleaned.endswith("/v1"):
        return True
    if not _URL_RE.match(url):
        return True
    parsed = urlparse(url)
    return not parsed.scheme or not parsed.netloc


def _is_protocol_health_body(payload: object) -> bool:
    return isinstance(payload, dict) and ("status" in payload or "key" in payload)


def _report_from_health_payload(
    params: SecretsParams,
    payload: dict[str, Any],
    *,
    connect_url: str | None,
) -> SecretsProbeReport:
    status = payload.get("status")
    key = payload.get("key")
    if status != "ok" or key != "ok":
        detail = f"status={status!r}, key={key!r}"
        return SecretsProbeReport(
            ok=False,
            exit_code=1,
            url=params.url,
            checks={},
            warnings=[],
            error=ProbeError("unhealthy", f"The secrets service is not healthy ({detail}).", True),
            missing=[],
            checked_via=connect_url,
        )
    backend = payload.get("backend")
    schema_version = payload.get("schema_version")
    library_version = payload.get("library_version")
    return SecretsProbeReport(
        ok=True,
        exit_code=0,
        url=params.url,
        checks={"health": "ok"},
        warnings=[],
        error=None,
        missing=[],
        backend=str(backend) if backend is not None else None,
        schema_version=int(schema_version) if isinstance(schema_version, int) else None,
        library_version=str(library_version) if isinstance(library_version, str) else None,
        checked_via=connect_url,
    )


def _unreachable_report(params: SecretsParams, *, connect_url: str | None) -> SecretsProbeReport:
    return SecretsProbeReport(
        ok=False,
        exit_code=3,
        url=params.url,
        checks={},
        warnings=[],
        error=ProbeError("unreachable", "The secrets service could not be reached.", True),
        missing=[],
        checked_via=connect_url,
    )


def _param_problem(raw: Mapping[str, str]) -> tuple[list[str], str | None]:
    missing: list[str] = []
    for name in PARAM_NAMES:
        value = raw.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(name)
    if missing:
        return missing, None
    url = str(raw["url"]).strip()
    token = str(raw["token"]).strip()
    if _invalid_url(url):
        return [], "Secrets service URL must be http(s)://host[:port][/path] without a /v1 suffix."
    if not _TOKEN_RE.match(token):
        return [], "Token must be a single sst_… value without spaces."
    return [], None


def probe_secrets(
    params: SecretsParams,
    *,
    connect_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> SecretsProbeReport:
    """Call GET /v1/health with Bearer token."""
    raw = {"url": params.url, "token": params.token}
    missing, message = _param_problem(raw)
    if missing or message:
        return SecretsProbeReport(
            ok=False,
            exit_code=2,
            url=params.url,
            checks={},
            warnings=[],
            error=ProbeError("invalid_params", message or "missing parameters"),
            missing=missing,
        )
    base = connect_url or params.url
    base = base.rstrip("/")
    health_url = f"{base}/v1/health"
    parsed_orig = urlparse(params.url)
    host_header = parsed_orig.netloc
    headers = {"Authorization": f"Bearer {params.token}", "Host": host_header}
    client = httpx.Client(transport=transport, timeout=5.0)
    try:
        try:
            response = client.get(health_url, headers=headers)
        except httpx.RequestError as exc:
            logger.debug("secrets probe request failed: %s", type(exc).__name__)
            return SecretsProbeReport(
                ok=False,
                exit_code=3,
                url=params.url,
                checks={},
                warnings=[],
                error=ProbeError("unreachable", "The secrets service could not be reached.", True),
                missing=[],
                checked_via=connect_url,
            )
    finally:
        client.close()

    if response.status_code in {401, 403}:
        return SecretsProbeReport(
            ok=False,
            exit_code=1,
            url=params.url,
            checks={},
            warnings=[],
            error=ProbeError("auth_failed", "The service refused the token."),
            missing=[],
            checked_via=connect_url,
        )
    if response.status_code in {200, 503}:
        try:
            payload = response.json()
        except ValueError:
            if response.status_code == 503:
                return _unreachable_report(params, connect_url=connect_url)
            return SecretsProbeReport(
                ok=False,
                exit_code=3,
                url=params.url,
                checks={},
                warnings=[],
                error=ProbeError(
                    "unreachable", "The secrets service returned an invalid response.", True
                ),
                missing=[],
                checked_via=connect_url,
            )
        if _is_protocol_health_body(payload):
            return _report_from_health_payload(params, payload, connect_url=connect_url)
        if response.status_code == 503:
            return _unreachable_report(params, connect_url=connect_url)
    if response.status_code >= 500 or response.status_code != 200:
        return _unreachable_report(params, connect_url=connect_url)
    try:
        payload = response.json()
    except ValueError:
        return SecretsProbeReport(
            ok=False,
            exit_code=3,
            url=params.url,
            checks={},
            warnings=[],
            error=ProbeError(
                "unreachable", "The secrets service returned an invalid response.", True
            ),
            missing=[],
            checked_via=connect_url,
        )
    if not isinstance(payload, dict) or not _is_protocol_health_body(payload):
        return _unreachable_report(params, connect_url=connect_url)
    return _report_from_health_payload(params, payload, connect_url=connect_url)
