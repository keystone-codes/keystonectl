"""secrets/v1 resource binding."""

from __future__ import annotations

from pathlib import Path

import yaml

from keystonectl.envfiles import read_env
from keystonectl.lock import load_lock
from keystonectl.resources import rotate
from keystonectl.resources.binding import unbind_consumer
from tests.support import private_file
from tests.support.resources import (
    Lab,
    install_scripted_probe,
    secrets_consumer,
    secrets_provider,
    secrets_report,
)

SST_TOKEN = "sst_test_" + "b" * 22


def _token_file(root: Path, name: str = "token", token: str = SST_TOKEN) -> str:
    path = root / name
    private_file(path, token + "\n")
    return str(path)


def test_optional_without_answer_skips_with_warning(tmp_path: Path) -> None:
    lab = Lab(tmp_path, [secrets_consumer(optional=True), secrets_provider()])
    result = lab.plan("box")
    assert result.code == 0
    assert not any(item["var"] == "KEYSTONE_SETUP_RESOURCE_SECRETS" for item in result.missing)
    assert not any(item["id"] == "resources.secrets" for item in result.actions)
    assert any(item["id"] == "optional_resource_skipped" for item in result.warnings)
    assert not (tmp_path / "packages" / "box.env").is_file()
    lock = load_lock(tmp_path / "services.lock.yaml")
    assert not lock.get("resources")


def test_required_secrets_still_asks(tmp_path: Path) -> None:
    lab = Lab(tmp_path, [secrets_consumer(), secrets_provider()])
    result = lab.plan("box")
    assert result.code == 2
    assert any(item["var"] == "KEYSTONE_SETUP_RESOURCE_SECRETS" for item in result.missing)


def test_optional_external_writes_url_and_token(tmp_path: Path, monkeypatch) -> None:
    lab = Lab(tmp_path, [secrets_consumer(optional=True), secrets_provider()])
    token_path = _token_file(tmp_path)
    env = {
        "KEYSTONE_SETUP_RESOURCE_SECRETS": "external",
        "KEYSTONE_SETUP_SECRETS_URL": "http://keystone-backend:8000/api/secrets",
        "KEYSTONE_SETUP_SERVICE_BOX_SECRETS_TOKEN_FILE": token_path,
    }
    install_scripted_probe(monkeypatch, "secrets", [secrets_report()])
    result = lab.apply("box", environ=env)
    assert result.code == 0
    package_env = read_env(tmp_path / "packages" / "box.env")
    assert package_env["SECRETS_URL"] == "http://keystone-backend:8000/api/secrets"
    assert package_env["SECRETS_TOKEN"] == SST_TOKEN
    lock = load_lock(tmp_path / "services.lock.yaml")
    resource = next(item for item in lock["resources"] if item["kind"] == "secrets")
    assert resource["params"]["url"] == package_env["SECRETS_URL"]
    assert resource["consumers"][0]["namespace"] == "stdio-box/box"
    dumped = yaml.safe_dump(lock)
    assert SST_TOKEN not in dumped
    assert SST_TOKEN not in lab.secrets.redact(str(result.to_dict()))


def test_token_on_command_line_refused(tmp_path: Path) -> None:
    from keystonectl.plan import run_service
    from tests.support.resources import BASE_ENV

    lab = Lab(tmp_path, [secrets_consumer(), secrets_provider()])
    result = run_service(
        tmp_path,
        "apply",
        "box",
        runner=lab.runner,
        secrets=lab.secrets,
        sets={
            "KEYSTONE_SETUP_RESOURCE_SECRETS": "external",
            "KEYSTONE_SETUP_SECRETS_URL": "http://secrets/api/secrets",
            "KEYSTONE_SETUP_SECRETS_TOKEN_FILE": _token_file(tmp_path),
        },
        deployer=lab.deployer,
        environ={**BASE_ENV},
        interactive=False,
        clock=lambda: __import__("datetime").datetime(
            2026, 10, 13, tzinfo=__import__("datetime").UTC
        ),
        defer_public=True,
    )
    assert result.error is not None
    assert result.error["id"] == "secret_in_argument"


def test_url_with_v1_refused(tmp_path: Path) -> None:
    lab = Lab(tmp_path, [secrets_consumer(), secrets_provider()])
    result = lab.apply(
        "box",
        environ={
            "KEYSTONE_SETUP_RESOURCE_SECRETS": "external",
            "KEYSTONE_SETUP_SECRETS_URL": "http://host/v1",
            "KEYSTONE_SETUP_SECRETS_TOKEN_FILE": _token_file(tmp_path),
        },
    )
    assert result.error is not None
    assert result.error["id"] == "secrets_url_invalid"


def test_token_without_sst_prefix_refused(tmp_path: Path) -> None:
    lab = Lab(tmp_path, [secrets_consumer(), secrets_provider()])
    result = lab.apply(
        "box",
        environ={
            "KEYSTONE_SETUP_RESOURCE_SECRETS": "external",
            "KEYSTONE_SETUP_SECRETS_URL": "http://secrets.local/api/secrets",
            "KEYSTONE_SETUP_SECRETS_TOKEN_FILE": _token_file(tmp_path, token="not-a-token"),
        },
    )
    assert result.error is not None
    assert result.error["id"] == "usage"


def test_optional_bound_kind_connects_without_answer(tmp_path: Path, monkeypatch) -> None:
    consumer_a = secrets_consumer("alpha")
    consumer_b = secrets_consumer("box", optional=True)
    lab = Lab(tmp_path, [consumer_a, consumer_b, secrets_provider()])
    token_path = _token_file(tmp_path)
    env = {
        "KEYSTONE_SETUP_RESOURCE_SECRETS": "external",
        "KEYSTONE_SETUP_SECRETS_URL": "http://secrets-shared/api/secrets",
        "KEYSTONE_SETUP_SERVICE_ALPHA_SECRETS_TOKEN_FILE": token_path,
    }
    install_scripted_probe(monkeypatch, "secrets", [secrets_report(), secrets_report()])
    first = lab.apply("alpha", environ=env)
    assert first.code == 0
    second = lab.plan(
        "box",
        environ={"KEYSTONE_SETUP_SERVICE_BOX_SECRETS_TOKEN_FILE": token_path},
    )
    assert second.code == 0
    assert not any(item["var"] == "KEYSTONE_SETUP_RESOURCE_SECRETS" for item in second.missing)


def test_catalog_provider_issues_token(tmp_path: Path, monkeypatch) -> None:
    lab = Lab(tmp_path, [secrets_consumer(), secrets_provider()])
    install_scripted_probe(monkeypatch, "secrets", [secrets_report()])
    result = lab.apply("box", environ={"KEYSTONE_SETUP_RESOURCE_SECRETS": "catalog"})
    assert result.code == 0
    run_args = next(call.args for call in lab.runner.calls if call.args[:2] == ("docker", "run"))
    joined = " ".join(run_args)
    assert "-v ks-pkg-secrets-service-data:/data" in joined
    assert "--name box" in joined
    assert "--namespace stdio-box/box" in joined
    assert "MINIO" not in joined
    env = read_env(tmp_path / "packages" / "box.env")
    assert env["SECRETS_URL"] == "http://secrets-service-server:8080"
    assert env["SECRETS_TOKEN"].startswith("sst_")


def test_catalog_script_without_token_file_fails(tmp_path: Path, monkeypatch) -> None:
    lab = Lab(tmp_path, [secrets_consumer(), secrets_provider()])
    lab.provision_code = 1
    result = lab.apply("box", environ={"KEYSTONE_SETUP_RESOURCE_SECRETS": "catalog"})
    assert result.error is not None
    assert result.error["id"] == "provision_failed"


def test_probe_failures_map_to_errors(tmp_path: Path, monkeypatch) -> None:
    cases = [
        (secrets_report(exit_code=1, code="auth_failed"), "secrets_access_denied"),
        (secrets_report(exit_code=3, code="unreachable"), "secrets_unreachable"),
        (secrets_report(exit_code=1, code="unhealthy"), "secrets_service_unhealthy"),
    ]
    for report, error_id in cases:
        root = tmp_path / error_id
        root.mkdir()
        local = Lab(root, [secrets_consumer(), secrets_provider()])
        install_scripted_probe(monkeypatch, "secrets", [report])
        token_path = _token_file(root)
        out = local.apply(
            "box",
            environ={
                "KEYSTONE_SETUP_RESOURCE_SECRETS": "external",
                "KEYSTONE_SETUP_SECRETS_URL": "http://secrets/api/secrets",
                "KEYSTONE_SETUP_SECRETS_TOKEN_FILE": token_path,
            },
        )
        assert out.error is not None
        assert out.error["id"] == error_id
        assert not (root / "packages" / "box.env").is_file()


def test_remove_consumer_reports_token_stays_valid(tmp_path: Path) -> None:
    lock = {
        "resources": [
            {
                "kind": "secrets",
                "origin": "catalog",
                "provider": "secrets-service",
                "consumers": [{"service": "box", "namespace": "stdio-box/box"}],
            }
        ]
    }
    messages = unbind_consumer(lock, "box")
    assert any("stays valid" in item for item in messages)


def test_one_provider_per_kind_secrets(tmp_path: Path, monkeypatch) -> None:
    install_scripted_probe(monkeypatch, "secrets", [secrets_report()])
    lab = Lab(tmp_path, [secrets_consumer(), secrets_provider()])
    token_path = _token_file(tmp_path)
    env = {
        "KEYSTONE_SETUP_RESOURCE_SECRETS": "external",
        "KEYSTONE_SETUP_SECRETS_URL": "http://secrets/api/secrets",
        "KEYSTONE_SETUP_SECRETS_TOKEN_FILE": token_path,
    }
    bound = lab.apply("box", environ=env)
    assert bound.code == 0, bound.error
    result = lab.apply("secrets-service")
    assert result.code == 3
    assert result.error is not None
    assert result.error["id"] == "resource_already_bound"


def test_rotate_secret_refuses_secrets(tmp_path: Path) -> None:
    from keystonectl.output import SecretRegistry
    from keystonectl.runner import FakeCommandRunner

    result = rotate.rotate_secret(
        tmp_path,
        "box",
        "secrets",
        runner=FakeCommandRunner([]),
        secrets=SecretRegistry(),
        sets={},
        environ={},
        interactive=False,
        clock=lambda: __import__("datetime").datetime.now(__import__("datetime").UTC),
    )
    assert result.error is not None
    assert result.error["id"] == "usage"
