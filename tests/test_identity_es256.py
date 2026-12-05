"""Install a package that verifies X-Keystone-Identity with the gateway's ES256 key."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from keystonectl.envfiles import read_env
from keystonectl.generate.install import ComposeDeployer
from keystonectl.layout import managed_env_values
from keystonectl.output import SecretRegistry
from keystonectl.plan import run_service
from tests.support.deploylab import DockerBox, prepare_root, runner_for

PACKAGES = Path(__file__).resolve().parent / "data" / "packages"
CLOCK = datetime(2026, 10, 13, tzinfo=UTC)
SENTINEL = "SENTINEL_ES256_KEY_VALUE"
JWKS_URL = "http://keystone:8080/.well-known/keystone-identity-jwks.json"
ISSUER = "https://mcp.example.com"

ES256 = {
    "alg": "ES256",
    "jwks_url_env": "BOX_IDENTITY_JWKS_URL",
    "issuer_env": "BOX_IDENTITY_ISSUER",
    "audience_env": "BOX_IDENTITY_AUDIENCE",
}


def _document(**identity: object) -> str:
    document = yaml.safe_load((PACKAGES / "file-mcp" / "keystone-service.yaml").read_text())
    document.pop("needs", None)
    document["containers"]["mcp"].pop("env", None)
    if identity:
        document["identity"] = {"signed_assertion": "required", **identity}
    return yaml.safe_dump(document)


def _gateway(
    *,
    signing: bool = True,
    hosts: str | None = "keystone",
    base: str | None = "https://mcp.example.com/",
    key: str = "configured",
    key_file: str | None = None,
) -> str:
    lines: list[str] = []
    if base is not None:
        lines.append(f"KEYSTONE_MCP_BASE_URL={base}")
    if hosts is not None:
        lines.append(f"KEYSTONE_MCP_ALLOWED_HOSTS={hosts}")
    if signing and key_file:
        lines.append(f"KEYSTONE_MCP_IDENTITY_SIGNING_KEY_FILE={key_file}")
    elif signing:
        lines.append(f"KEYSTONE_MCP_IDENTITY_SIGNING_KEY={key}")
    return "\n".join(lines) + "\n"


def _run(
    root: Path,
    text: str,
    *,
    verb: str = "apply",
    box: DockerBox | None = None,
    reset: bool = True,
    gateway: str | None = None,
):
    manifests = {"file-mcp": text}
    if reset:
        catalog = prepare_root(root, manifests)
        if gateway is not None:
            (root / ".env").write_text(gateway, encoding="utf-8")
    else:
        catalog = (root / ".keystonectl" / "catalogs" / "local" / "catalog.yaml").read_text()
    box = box or DockerBox()
    runner = runner_for(manifests, box, catalog)
    result = run_service(
        root,
        verb,
        "file-mcp",
        runner=runner,
        secrets=SecretRegistry(),
        sets={},
        environ={"KEYSTONE_SETUP_KEYSTONE_MCP_VERSION": "0.5.0"},
        interactive=False,
        clock=lambda: CLOCK,
        deployer=ComposeDeployer(),
        defer_public=True,
    )
    return result, runner, box


def _assert_not_installed(root: Path) -> None:
    lock = yaml.safe_load((root / "services.lock.yaml").read_text(encoding="utf-8"))
    assert not lock.get("services")
    assert not (root / "packages" / "file-mcp.yml").exists()
    registry = yaml.safe_load((root / "keystonectl" / "upstreams.yaml").read_text(encoding="utf-8"))
    assert registry["entries"] == []


def _lock(root: Path) -> dict:
    return yaml.safe_load((root / "services.lock.yaml").read_text(encoding="utf-8"))


def _registry(root: Path) -> dict:
    return yaml.safe_load((root / "keystonectl" / "upstreams.yaml").read_text(encoding="utf-8"))


def test_install_es256_writes_no_identity_secret(tmp_path: Path) -> None:
    root = tmp_path / "root"
    result, _runner, _box = _run(root, _document(**ES256), gateway=_gateway())
    assert result.code == 0, result.error
    managed = managed_env_values((root / ".env").read_text(encoding="utf-8"))
    assert "KEYSTONE_MCP_UPSTREAM_FILES_BEARER" in managed
    assert "KEYSTONE_MCP_UPSTREAM_FILES_IDENTITY_SECRET" not in managed
    facade = read_env(root / "packages" / "file-mcp.mcp.env")
    assert facade["BOX_IDENTITY_JWKS_URL"] == JWKS_URL
    assert facade["BOX_IDENTITY_ISSUER"] == ISSUER
    assert facade["BOX_IDENTITY_AUDIENCE"] == "file-mcp"
    assert "BOX_IDENTITY_SECRET" not in facade
    assert "FILE_MCP_IDENTITY_SECRET" not in facade
    assert _lock(root)["services"][0]["env"]["keystone"] == ["KEYSTONE_MCP_UPSTREAM_FILES_BEARER"]
    assert _registry(root)["entries"][0]["auth"] == {
        "bearer_env": "KEYSTONE_MCP_UPSTREAM_FILES_BEARER",
        "identity_alg": "ES256",
    }


def test_signing_key_missing_refuses_plan_and_install(tmp_path: Path) -> None:
    text = _document(**ES256)
    gateway = _gateway(signing=False)
    planned, _runner, _box = _run(tmp_path / "plan", text, verb="plan", gateway=gateway)
    assert planned.code == 3
    assert planned.error["id"] == "identity_signing_key_missing"
    _assert_not_installed(tmp_path / "plan")
    installed, _runner, _box = _run(tmp_path / "install", text, gateway=gateway)
    assert installed.code == 3
    assert installed.error["id"] == "identity_signing_key_missing"
    _assert_not_installed(tmp_path / "install")
    assert "managed block" not in (tmp_path / "install" / ".env").read_text(encoding="utf-8")


def test_signing_key_file_counts(tmp_path: Path) -> None:
    gateway = _gateway(key_file="/var/lib/keystone/identity.pem")
    result, _runner, _box = _run(
        tmp_path / "root",
        _document(**ES256),
        verb="plan",
        gateway=gateway,
    )
    assert result.code == 0, result.error


def test_allowed_hosts_missing_refuses(tmp_path: Path) -> None:
    text = _document(**ES256)
    gateway = _gateway(hosts="other")
    planned, _runner, _box = _run(tmp_path / "plan", text, verb="plan", gateway=gateway)
    assert planned.error["id"] == "identity_jwks_unreachable"
    _assert_not_installed(tmp_path / "plan")
    installed, _runner, _box = _run(tmp_path / "install", text, gateway=gateway)
    assert installed.error["id"] == "identity_jwks_unreachable"
    _assert_not_installed(tmp_path / "install")


def test_allowed_hosts_with_port_ok(tmp_path: Path) -> None:
    result, _runner, _box = _run(
        tmp_path / "root",
        _document(**ES256),
        gateway=_gateway(hosts="keystone:8080"),
    )
    assert result.code == 0, result.error


def test_live_jwks_empty_refuses(tmp_path: Path) -> None:
    text = _document(**ES256)
    gateway = _gateway()
    planned, _runner, _box = _run(tmp_path / "plan", text, verb="plan", gateway=gateway)
    assert planned.code == 0, planned.error
    box = DockerBox()
    box.keystone_id = "cid"
    box.jwks_stdout = "keys:0\n"
    installed, _runner, _box = _run(tmp_path / "install", text, box=box, gateway=gateway)
    assert installed.error["id"] == "identity_signing_key_missing"
    _assert_not_installed(tmp_path / "install")


def test_live_jwks_421_refuses(tmp_path: Path) -> None:
    box = DockerBox()
    box.keystone_id = "cid"
    box.jwks_stdout = "status:421\n"
    result, _runner, _box = _run(
        tmp_path / "root",
        _document(**ES256),
        box=box,
        gateway=_gateway(),
    )
    assert result.error["id"] == "identity_jwks_unreachable"
    assert "KEYSTONE_MCP_ALLOWED_HOSTS" in result.error["hint"]
    _assert_not_installed(tmp_path / "root")


def test_gateway_stopped_warns_unchecked(tmp_path: Path) -> None:
    result, _runner, _box = _run(tmp_path / "root", _document(**ES256), gateway=_gateway())
    assert result.code == 0, result.error
    assert any(item["id"] == "identity_jwks_unchecked" for item in result.warnings)
    assert (tmp_path / "root" / "packages" / "file-mcp.yml").is_file()


def test_issuer_unknown_refuses(tmp_path: Path) -> None:
    result, _runner, _box = _run(
        tmp_path / "root",
        _document(**ES256),
        gateway=_gateway(base=None),
    )
    assert result.code == 3
    assert result.error["id"] == "identity_issuer_unknown"
    _assert_not_installed(tmp_path / "root")


def test_upgrade_hs256_to_es256_drops_identity_secret(tmp_path: Path) -> None:
    root = tmp_path / "root"
    first, _runner, _box = _run(root, _document(), gateway=_gateway())
    assert first.code == 0, first.error
    before = managed_env_values((root / ".env").read_text(encoding="utf-8"))
    assert "KEYSTONE_MCP_UPSTREAM_FILES_IDENTITY_SECRET" in before
    old_secret = read_env(root / "packages" / "file-mcp.mcp.env")["FILE_MCP_IDENTITY_SECRET"]
    box = DockerBox()
    box.keystone_id = "cid"
    box.jwks_stdout = "keys:1\n"
    second, runner, _box = _run(root, _document(**ES256), box=box, reset=False)
    assert second.code == 0, second.error
    after = managed_env_values((root / ".env").read_text(encoding="utf-8"))
    assert "KEYSTONE_MCP_UPSTREAM_FILES_IDENTITY_SECRET" not in after
    assert "KEYSTONE_MCP_UPSTREAM_FILES_BEARER" in after
    facade = read_env(root / "packages" / "file-mcp.mcp.env")
    assert "FILE_MCP_IDENTITY_SECRET" not in facade
    assert old_secret not in facade.values()
    assert _registry(root)["entries"][0]["auth"]["identity_alg"] == "ES256"
    assert "identity_secret_env" not in _registry(root)["entries"][0]["auth"]
    commands = [" ".join(call.args) for call in runner.calls]
    assert any("restart" in command or "--force-recreate" in command for command in commands)


def test_signing_key_never_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result, runner, _box = _run(
        tmp_path / "root",
        _document(**ES256),
        gateway=_gateway(key=SENTINEL),
    )
    assert result.code == 0, result.error
    blob = json.dumps(asdict(result), default=str)
    assert SENTINEL not in blob
    assert SENTINEL not in caplog.text
    for call in runner.calls:
        assert SENTINEL not in " ".join(call.args)
        if call.env:
            assert SENTINEL not in " ".join(str(value) for value in call.env.values())
        if call.input:
            assert SENTINEL not in call.input
