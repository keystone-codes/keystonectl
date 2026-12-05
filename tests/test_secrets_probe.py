"""secrets_probe unit tests on httpx.MockTransport."""

from __future__ import annotations

import json
import logging

import httpx

from keystonectl.resources.secrets_probe import SecretsParams, probe_secrets

GOOD_TOKEN = "sst_test_" + "a" * 20
BASE_URL = "http://secrets.example/api/secrets"


def _transport(status: int, body: object) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


def test_ok_reports_backend_and_versions() -> None:
    body = {
        "status": "ok",
        "key": "ok",
        "backend": "local-sqlite",
        "schema_version": 1,
        "library_version": "0.1.0",
    }
    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=_transport(200, body),
    )
    assert report.exit_code == 0
    assert report.backend == "local-sqlite"
    assert report.schema_version == 1
    assert report.library_version == "0.1.0"


def test_missing_params_exit_2() -> None:
    report = probe_secrets(SecretsParams(url="", token=""), transport=_transport(200, {}))
    assert report.exit_code == 2
    assert report.missing


def test_url_with_v1_exit_2() -> None:
    report = probe_secrets(
        SecretsParams(url="http://host/v1", token=GOOD_TOKEN),
        transport=_transport(200, {}),
    )
    assert report.exit_code == 2


def test_401_auth_failed() -> None:
    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=_transport(401, {"detail": "no_token"}),
    )
    assert report.exit_code == 1
    assert report.error is not None
    assert report.error.code == "auth_failed"


def test_unreachable_exit_3() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=httpx.MockTransport(handler),
    )
    assert report.exit_code == 3
    assert report.error is not None
    assert report.error.code == "unreachable"


def test_unhealthy_key_mismatch() -> None:
    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=_transport(200, {"status": "ok", "key": "bad"}),
    )
    assert report.exit_code == 1
    assert report.error is not None
    assert report.error.code == "unhealthy"


def test_host_header_kept_on_connect_url() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["host"] = request.headers.get("host", "")
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"status": "ok", "key": "ok", "backend": "x"})

    probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        connect_url="http://10.0.0.8/api/secrets",
        transport=httpx.MockTransport(handler),
    )
    assert seen["host"] == "secrets.example"
    assert seen["url"].endswith("/v1/health")


def test_503_with_protocol_unhealthy() -> None:
    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=_transport(503, {"status": "ok", "key": "bad"}),
    )
    assert report.exit_code == 1
    assert report.error is not None
    assert report.error.code == "unhealthy"


def test_503_with_protocol_ok() -> None:
    body = {
        "status": "ok",
        "key": "ok",
        "backend": "local-sqlite",
        "schema_version": 1,
        "library_version": "0.1.0",
    }
    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=_transport(503, body),
    )
    assert report.exit_code == 0
    assert report.backend == "local-sqlite"


def test_503_without_protocol_unreachable() -> None:
    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=_transport(503, {"detail": "overloaded"}),
    )
    assert report.exit_code == 3
    assert report.error is not None
    assert report.error.code == "unreachable"


def test_200_without_protocol_unhealthy() -> None:
    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=_transport(200, {"detail": "not-health"}),
    )
    assert report.exit_code == 1
    assert report.error is not None
    assert report.error.code == "unhealthy"


def test_token_never_in_report_or_logs(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    report = probe_secrets(
        SecretsParams(url=BASE_URL, token=GOOD_TOKEN),
        transport=_transport(200, {"status": "ok", "key": "ok"}),
    )
    blob = json.dumps(report.to_json_dict()) + caplog.text + repr(report)
    assert GOOD_TOKEN not in blob
