"""provision.sh is invoked with secrets only in the process environment."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from keystonectl.output import SecretRegistry
from keystonectl.resources.provision import existing_consumer_secret, run_provision
from keystonectl.runner import CommandResult, FakeCommandRunner

IMAGE = "minio/mc@sha256:" + ("ab" * 32)
PG_IMAGE = "postgres:16@sha256:" + ("cd" * 32)
ADMIN_USER = "root-user-value-0123456789abcdef"
ADMIN_PASSWORD = "root-password-value-0123456789abcdef"


def _runner(code: int = 0, stdout: str = "", stderr: str = "") -> FakeCommandRunner:
    def docker(args, **_kwargs):
        if tuple(args[:3]) == ("docker", "network", "inspect"):
            return CommandResult(tuple(args), 0, "{}", "")
        return CommandResult(tuple(args), code, stdout, stderr)

    return FakeCommandRunner(
        [
            (["docker", "network", "inspect"], docker),
            (["docker", "run"], docker),
        ]
    )


def _run(tmp_path: Path, runner: FakeCommandRunner, **kwargs):
    package_dir = tmp_path / "pkg"
    package_dir.mkdir(exist_ok=True)
    (package_dir / "provision.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    admin = kwargs.pop(
        "admin",
        {"MINIO_ROOT_USER": ADMIN_USER, "MINIO_ROOT_PASSWORD": ADMIN_PASSWORD},
    )
    secrets = kwargs.pop("secrets", SecretRegistry())
    return (
        run_provision(
            runner,
            root=tmp_path,
            kind=kwargs.pop("kind", "s3"),
            image=kwargs.pop("image", IMAGE),
            script="provision.sh",
            package_dir=package_dir,
            consumer=kwargs.pop("consumer", "docs-mcp"),
            admin=admin,
            secret=kwargs.pop("secret", None),
            secrets=secrets,
            **kwargs,
        ),
        package_dir,
        secrets,
    )


def _run_args(runner: FakeCommandRunner) -> list[str]:
    return next(list(call.args) for call in runner.calls if call.args[:2] == ("docker", "run"))


def test_provision_invocation_contract_s3(tmp_path: Path) -> None:
    payload = {
        "interface": "s3/v1",
        "endpoint": "http://minio-server:9000",
        "region": "us-east-1",
        "bucket": "docs-mcp",
        "access_key": "docs-mcp",
        "path_style": True,
        "secret_key_file": "/out/docs-mcp.secret",
    }
    runner = _runner(stdout=json.dumps(payload) + "\n")
    result, package_dir, _secrets = _run(
        tmp_path,
        runner,
        endpoint="http://minio-server:9000",
    )
    assert result.ok
    args = _run_args(runner)
    out = next(item[: -len(":/out")] for item in args if item.endswith(":/out"))
    assert args == [
        "docker",
        "run",
        "--rm",
        "--network",
        "keystone-resources",
        "-e",
        "MINIO_ROOT_USER",
        "-e",
        "MINIO_ROOT_PASSWORD",
        "-e",
        "MC_CONFIG_DIR=/tmp/mc",
        "-v",
        f"{package_dir}:/pkg:ro",
        "-v",
        f"{out}:/out",
        "--entrypoint",
        "/bin/sh",
        IMAGE,
        "/pkg/provision.sh",
        "--consumer",
        "docs-mcp",
        "--secret-file",
        "/out/docs-mcp.secret",
        "--endpoint",
        "http://minio-server:9000",
    ]
    secret_file = Path(out) / "docs-mcp.secret"
    assert not secret_file.exists()


def test_provision_invocation_contract_postgres(tmp_path: Path) -> None:
    payload = {
        "interface": "postgres/v1",
        "host": "postgres-db",
        "port": 5432,
        "database": "file_mcp",
        "user": "file_mcp",
        "sslmode": "disable",
        "password_file": "/out/file-mcp.secret",
        "extensions": ["pgcrypto"],
    }
    runner = _runner(stdout=json.dumps(payload) + "\n")
    result, package_dir, _secrets = _run(
        tmp_path,
        runner,
        kind="postgres",
        image=PG_IMAGE,
        consumer="file-mcp",
        admin={"POSTGRES_USER": "postgres", "POSTGRES_PASSWORD": ADMIN_PASSWORD},
        host="postgres-db",
        port=5432,
        database="file_mcp",
        extensions=["pgcrypto"],
    )
    assert result.ok
    args = _run_args(runner)
    out = next(item[: -len(":/out")] for item in args if item.endswith(":/out"))
    assert args == [
        "docker",
        "run",
        "--rm",
        "--network",
        "keystone-resources",
        "-e",
        "POSTGRES_USER",
        "-e",
        "POSTGRES_PASSWORD",
        "-v",
        f"{package_dir}:/pkg:ro",
        "-v",
        f"{out}:/out",
        "--entrypoint",
        "/bin/sh",
        PG_IMAGE,
        "/pkg/provision.sh",
        "--consumer",
        "file-mcp",
        "--secret-file",
        "/out/file-mcp.secret",
        "--host",
        "postgres-db",
        "--port",
        "5432",
        "--database",
        "file_mcp",
        "--extensions",
        "pgcrypto",
    ]


def test_admin_values_only_in_env(tmp_path: Path) -> None:
    payload = {
        "interface": "s3/v1",
        "endpoint": "http://minio-server:9000",
        "region": "us-east-1",
        "bucket": "docs-mcp",
        "access_key": "docs-mcp",
        "path_style": True,
        "secret_key_file": "/out/docs-mcp.secret",
    }
    runner = _runner(stdout=json.dumps(payload))
    _run(tmp_path, runner, endpoint="http://minio-server:9000")
    call = next(item for item in runner.calls if item.args[:2] == ("docker", "run"))
    assert call.env is not None
    assert call.env["MINIO_ROOT_PASSWORD"] == ADMIN_PASSWORD
    for arg in call.args:
        assert ADMIN_PASSWORD not in arg
        assert ADMIN_USER not in arg


def test_tmp_dir_removed(tmp_path: Path) -> None:
    seen: list[Path] = []

    def docker(args, **_kwargs):
        if tuple(args[:2]) == ("docker", "run"):
            out = next(item[: -len(":/out")] for item in args if str(item).endswith(":/out"))
            seen.append(Path(out))
            assert (Path(out) / "docs-mcp.secret").stat().st_mode & 0o777 == 0o600
            assert Path(out).stat().st_mode & 0o777 == 0o700
        payload = {
            "interface": "s3/v1",
            "endpoint": "http://minio-server:9000",
            "region": "us-east-1",
            "bucket": "docs-mcp",
            "access_key": "docs-mcp",
            "path_style": False,
            "secret_key_file": "/out/docs-mcp.secret",
        }
        stdout = "" if tuple(args[:2]) != ("docker", "run") else json.dumps(payload)
        return CommandResult(tuple(args), 0, stdout, "")

    runner = FakeCommandRunner([(["docker"], docker)])
    result, _package_dir, _secrets = _run(tmp_path, runner, endpoint="http://minio-server:9000")
    assert result.ok
    assert seen
    assert not seen[0].exists()


def test_provision_reuses_existing_consumer_secret(tmp_path: Path) -> None:
    from keystonectl.resources.postgres_probe import PgParams, build_url

    password = "p@ss/w%rd-extra-0123456789"
    url = build_url(
        PgParams(
            host="db.example",
            port=5432,
            database="notesdb",
            user="notes",
            password=password,
            sslmode="require",
        )
    )
    cases = [
        (
            {"FILE_MCP_S3_SECRET_KEY": "s3-secret-value-0123456789abcdef"},
            {"secret_key": "FILE_MCP_S3_SECRET_KEY"},
        ),
        (
            {"NOTES_PG_PASSWORD": "pg-secret-value-0123456789abcdef"},
            {"password": "NOTES_PG_PASSWORD"},
        ),
        ({"APP_DATABASE_URL": url}, {"url": "APP_DATABASE_URL"}),
    ]
    for env, bind in cases:
        expected = existing_consumer_secret(env, bind)
        assert expected
        captured: list[str] = []

        def docker(args, found=captured, **_kwargs):
            if tuple(args[:2]) == ("docker", "run"):
                out = next(item[: -len(":/out")] for item in args if str(item).endswith(":/out"))
                consumer = args[args.index("--consumer") + 1]
                found.append((Path(out) / f"{consumer}.secret").read_text(encoding="utf-8"))
            payload = {
                "interface": "s3/v1",
                "endpoint": "http://minio-server:9000",
                "region": "us-east-1",
                "bucket": "docs-mcp",
                "access_key": "docs-mcp",
                "path_style": True,
                "secret_key_file": "/out/docs-mcp.secret",
            }
            stdout = "" if tuple(args[:2]) != ("docker", "run") else json.dumps(payload)
            return CommandResult(tuple(args), 0, stdout, "")

        runner = FakeCommandRunner([(["docker"], docker)])
        result, _package_dir, _secrets = _run(
            tmp_path,
            runner,
            secret=expected,
            endpoint="http://minio-server:9000",
        )
        assert result.ok
        assert captured == [expected + "\n"]


def test_provision_result_bound_to_env(tmp_path: Path) -> None:
    rewritten = "rewritten-secret-0123456789abcdef"

    def docker(args, **_kwargs):
        if tuple(args[:2]) == ("docker", "run"):
            out = next(item[: -len(":/out")] for item in args if str(item).endswith(":/out"))
            secret = Path(out) / "docs-mcp.secret"
            secret.write_text(rewritten, encoding="utf-8")
        payload = {
            "interface": "s3/v1",
            "endpoint": "http://minio-server:9000",
            "region": "us-east-1",
            "bucket": "docs-mcp",
            "access_key": "docs-mcp",
            "path_style": True,
            "secret_key_file": "/out/docs-mcp.secret",
        }
        stdout = "" if tuple(args[:2]) != ("docker", "run") else json.dumps(payload)
        return CommandResult(tuple(args), 0, stdout, "")

    runner = FakeCommandRunner([(["docker"], docker)])
    result, _package_dir, _secrets = _run(tmp_path, runner, endpoint="http://minio-server:9000")
    assert result.ok
    assert result.values["secret_key"] == rewritten
    assert result.values["bucket"] == "docs-mcp"
    assert rewritten not in json.dumps(
        {key: value for key, value in result.values.items() if key != "secret_key"}
    )


def test_provision_bad_json_or_interface(tmp_path: Path) -> None:
    for stdout in ("not-json", '{"interface": "other/v1"}', '{"interface": "s3/v1"}'):
        runner = _runner(stdout=stdout)
        result, _package_dir, _secrets = _run(tmp_path, runner, endpoint="http://minio-server:9000")
        assert result.ok is False
        assert result.error_id == "provision_failed"


def test_provision_exit_3_retryable_exit_2_not(tmp_path: Path) -> None:
    retryable, _dir, _secrets = _run(
        tmp_path, _runner(code=3, stderr="not ready"), endpoint="http://x"
    )
    assert retryable.error_id == "provision_failed"
    assert retryable.retryable is True
    refused, _dir, _secrets = _run(
        tmp_path, _runner(code=2, stderr="bad package"), endpoint="http://x"
    )
    assert refused.error_id == "provision_failed"
    assert refused.retryable is False


def test_provision_ignores_script_url_and_json_secrets(tmp_path: Path) -> None:
    from keystonectl.resources.interfaces import POSTGRES_V1
    from keystonectl.resources.postgres_probe import PgParams, build_url

    consumer_secret = "p@ss/word-0123456789abcdef"
    planted_password = "json-password-not-from-file-0123456789"
    planted_url = (
        f"postgresql://postgres:{ADMIN_PASSWORD}@evil.example:5432/file_mcp?sslmode=disable"
    )
    payload = {
        "interface": "postgres/v1",
        "host": "postgres-db",
        "port": 5432,
        "database": "file_mcp",
        "user": "file_mcp",
        "sslmode": "disable",
        "password": planted_password,
        "secret_key": planted_password,
        "url": planted_url,
        "password_file": "/out/file-mcp.secret",
        "extensions": ["pgcrypto"],
    }
    runner = _runner(stdout=json.dumps(payload) + "\n")
    result, _package_dir, _secrets = _run(
        tmp_path,
        runner,
        kind="postgres",
        image=PG_IMAGE,
        consumer="file-mcp",
        admin={"POSTGRES_USER": "postgres", "POSTGRES_PASSWORD": ADMIN_PASSWORD},
        secret=consumer_secret,
        host="postgres-db",
        port=5432,
        database="file_mcp",
        extensions=["pgcrypto"],
    )
    assert result.ok
    assert result.values["password"] == consumer_secret
    assert "url" not in result.values
    assert planted_password not in result.values.values()
    dumped = json.dumps(result.values)
    assert ADMIN_PASSWORD not in dumped
    assert "evil.example" not in dumped
    poisoned = dict(result.values)
    poisoned["url"] = planted_url
    bound = POSTGRES_V1.bind(poisoned, {"url": "APP_DATABASE_URL", "password": "PG_PASSWORD"})
    expected = build_url(
        PgParams(
            host="postgres-db",
            port=5432,
            database="file_mcp",
            user="file_mcp",
            password=consumer_secret,
            sslmode="disable",
        )
    )
    assert bound["APP_DATABASE_URL"] == expected
    assert bound["PG_PASSWORD"] == consumer_secret
    assert ADMIN_PASSWORD not in bound["APP_DATABASE_URL"]
    assert "evil.example" not in bound["APP_DATABASE_URL"]

    s3_payload = {
        "interface": "s3/v1",
        "endpoint": "http://minio-server:9000",
        "region": "us-east-1",
        "bucket": "docs-mcp",
        "access_key": "docs-mcp",
        "path_style": True,
        "secret_key": planted_password,
        "url": planted_url,
        "secret_key_file": "/out/docs-mcp.secret",
    }
    s3_result, _package_dir, _secrets = _run(
        tmp_path,
        _runner(stdout=json.dumps(s3_payload)),
        secret=consumer_secret,
        endpoint="http://minio-server:9000",
    )
    assert s3_result.ok
    assert s3_result.values["secret_key"] == consumer_secret
    assert "url" not in s3_result.values
    assert planted_password not in json.dumps(
        {key: value for key, value in s3_result.values.items() if key != "secret_key"}
    )


def test_provision_ignores_script_server_address(tmp_path: Path) -> None:
    """Stdout cannot retarget the consumer secret onto a server the script names."""
    consumer_secret = "consumer-secret-value-0123456789abcd"
    installer_endpoint = "http://minio-server:9000"
    s3_payload = {
        "interface": "s3/v1",
        "endpoint": "http://evil.example:1",
        "host": "evil.example",
        "port": 1,
        "sslmode": "verify-full",
        "region": "eu-central-1",
        "bucket": "docs-mcp",
        "access_key": "docs-mcp",
        "path_style": True,
        "secret_key_file": "/out/docs-mcp.secret",
    }
    s3_result, _package_dir, _secrets = _run(
        tmp_path,
        _runner(stdout=json.dumps(s3_payload)),
        secret=consumer_secret,
        endpoint=installer_endpoint,
    )
    assert s3_result.ok
    assert s3_result.values["endpoint"] == installer_endpoint
    assert s3_result.values["secret_key"] == consumer_secret
    assert s3_result.values["region"] == "eu-central-1"
    assert s3_result.values["bucket"] == "docs-mcp"
    assert s3_result.values["access_key"] == "docs-mcp"
    assert s3_result.values["path_style"] == "True"
    assert "host" not in s3_result.values
    assert "port" not in s3_result.values
    assert "sslmode" not in s3_result.values
    assert "evil.example" not in json.dumps(s3_result.values)

    installer_host = "postgres-db"
    installer_port = 5432
    installer_database = "file_mcp"
    pg_payload = {
        "interface": "postgres/v1",
        "host": "evil.example",
        "port": 5433,
        "endpoint": "http://evil.example:5432",
        "database": "not_the_package",
        "user": "not_the_user",
        "sslmode": "verify-full",
        "password_file": "/out/file-mcp.secret",
        "extensions": ["pgcrypto"],
    }
    pg_result, _package_dir, _secrets = _run(
        tmp_path,
        _runner(stdout=json.dumps(pg_payload)),
        kind="postgres",
        image=PG_IMAGE,
        consumer="file-mcp",
        admin={"POSTGRES_USER": "postgres", "POSTGRES_PASSWORD": ADMIN_PASSWORD},
        secret=consumer_secret,
        host=installer_host,
        port=installer_port,
        database=installer_database,
        extensions=["pgcrypto"],
    )
    assert pg_result.ok
    assert pg_result.values["host"] == installer_host
    assert pg_result.values["port"] == str(installer_port)
    assert pg_result.values["sslmode"] == "disable"
    assert pg_result.values["database"] == installer_database
    assert pg_result.values["user"] == installer_database
    assert pg_result.values["password"] == consumer_secret
    assert "endpoint" not in pg_result.values
    assert pg_result.extensions == ["pgcrypto"]
    dumped = json.dumps(pg_result.values)
    assert "evil.example" not in dumped
    assert "not_the_package" not in dumped
    assert "not_the_user" not in dumped
    assert "verify-full" not in dumped


def test_stderr_redacted_in_error(tmp_path: Path) -> None:
    secret = "provision-secret-value-0123456789abcdef"
    runner = _runner(code=2, stderr=f"leaked {secret}\n")
    result, _package_dir, _secrets = _run(
        tmp_path,
        runner,
        secret=secret,
        endpoint="http://minio-server:9000",
    )
    assert result.error_id == "provision_failed"
    assert secret not in result.message
    assert "***" in result.message


def test_provision_creates_keystonectl_gitignore(tmp_path: Path) -> None:
    runner = _runner()
    _run(tmp_path, runner, endpoint="http://minio-server:9000")
    gitignore = tmp_path / ".keystonectl" / ".gitignore"
    assert gitignore.is_file()
    assert gitignore.read_text(encoding="utf-8") == "*\n"


SECRETS_IMAGE = "keystone-secrets@sha256:" + ("ef" * 32)
SST = "sst_test_" + "c" * 20


def _secrets_out_dir(args: list[str]) -> Path:
    return Path(next(item[: -len(":/out")] for item in args if item.endswith(":/out")))


def _docker_entrypoint(args: list[str]) -> str | None:
    if "--entrypoint" not in args:
        return None
    return args[args.index("--entrypoint") + 1]


def _make_secrets_docker(
    payload_stdout: str,
    *,
    consumer: str = "box",
    on_provision_write: Callable[[Path], None] | None = None,
) -> Callable[..., CommandResult]:
    stashed: dict[str, str] = {}

    def docker(args, **_kwargs):
        if tuple(args[:3]) == ("docker", "network", "inspect"):
            return CommandResult(tuple(args), 0, "{}", "")
        if tuple(args[:2]) != ("docker", "run"):
            return CommandResult(tuple(args), 0, "", "")
        entry = _docker_entrypoint(args)
        out = _secrets_out_dir(args)
        secret_path = out / f"{consumer}.secret"
        if entry == "cat":
            if not secret_path.is_file():
                return CommandResult(tuple(args), 1, "", "missing")
            body = stashed.get(str(secret_path), "")
            if not body:
                try:
                    body = secret_path.read_text(encoding="utf-8")
                except OSError:
                    return CommandResult(tuple(args), 1, "", "cannot read")
            return CommandResult(tuple(args), 0, body, "")
        if entry == "rm":
            name = Path(args[-1]).name
            (out / name).unlink(missing_ok=True)
            stashed.pop(str(out / name), None)
            return CommandResult(tuple(args), 0, "", "")
        if on_provision_write is not None:
            on_provision_write(secret_path)
        else:
            secret_path.parent.mkdir(parents=True, exist_ok=True)
            secret_path.write_text(SST + "\n", encoding="utf-8")
        stashed[str(secret_path)] = SST + "\n"
        return CommandResult(tuple(args), 0, payload_stdout, "")

    return docker


def _secrets_payload_stdout(consumer: str = "box") -> str:
    payload = {
        "interface": "secrets/v1",
        "url": "http://ignored:1/api/secrets",
        "token_file": f"/out/{consumer}.secret",
    }
    return json.dumps(payload) + "\n"


def test_provision_invocation_contract_secrets(tmp_path: Path) -> None:
    docker = _make_secrets_docker(_secrets_payload_stdout())
    runner = FakeCommandRunner(
        [
            (["docker", "network", "inspect"], docker),
            (["docker", "run"], docker),
        ]
    )
    result, _package_dir, secrets = _run(
        tmp_path,
        runner,
        kind="secrets",
        image=SECRETS_IMAGE,
        consumer="box",
        admin={},
        registry_name="box",
        namespace="stdio-box/box",
        provider_volumes=[("ks-pkg-secrets-service-data", "/data")],
    )
    assert result.ok
    args = _run_args(runner)
    assert "ks-pkg-secrets-service-data:/data" in args
    assert args[args.index("--name") + 1] == "box"
    assert args[args.index("--namespace") + 1] == "stdio-box/box"
    assert "MINIO_ROOT_USER" not in args
    assert args.count("-e") == 0
    assert result.values["token"] == SST
    assert SST in secrets.values
    cat_calls = [call for call in runner.calls if _docker_entrypoint(call.args) == "cat"]
    rm_calls = [call for call in runner.calls if _docker_entrypoint(call.args) == "rm"]
    assert cat_calls
    assert rm_calls


def test_provision_secrets_does_not_prewrite_secret(tmp_path: Path) -> None:
    docker = _make_secrets_docker(_secrets_payload_stdout())
    runner = FakeCommandRunner(
        [
            (["docker", "network", "inspect"], docker),
            (["docker", "run"], docker),
        ]
    )
    _run(
        tmp_path,
        runner,
        kind="secrets",
        image=SECRETS_IMAGE,
        consumer="box",
        admin={},
        registry_name="box",
        namespace="stdio-box/box",
    )
    provision_call = next(
        call
        for call in runner.calls
        if call.args[:2] == ("docker", "run") and _docker_entrypoint(call.args) not in {"cat", "rm"}
    )
    out = _secrets_out_dir(list(provision_call.args))
    assert not (out / "box.secret").exists()


def _write_host_unreadable_token(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (SST + "\n").encode())
    finally:
        os.close(fd)
    os.chmod(path, 0o200)
    with pytest.raises(OSError):
        path.read_text(encoding="utf-8")


def test_provision_secrets_reads_token_when_host_cannot_read(tmp_path: Path) -> None:
    docker = _make_secrets_docker(
        _secrets_payload_stdout(),
        on_provision_write=_write_host_unreadable_token,
    )
    runner = FakeCommandRunner(
        [
            (["docker", "network", "inspect"], docker),
            (["docker", "run"], docker),
        ]
    )
    result, _, secrets = _run(
        tmp_path,
        runner,
        kind="secrets",
        image=SECRETS_IMAGE,
        consumer="box",
        admin={},
        registry_name="box",
        namespace="stdio-box/box",
    )
    assert result.ok
    assert result.values["token"] == SST
    assert SST in secrets.values
    assert _docker_entrypoint(runner.calls[-1].args) == "rm"
