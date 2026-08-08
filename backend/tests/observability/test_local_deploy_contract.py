"""Offline contract checks for the versioned local Langfuse deployment."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEPLOY_ROOT = PROJECT_ROOT / "deploy" / "langfuse"
COMPOSE_PATH = DEPLOY_ROOT / "compose.yml"


def _compose() -> dict[str, object]:
    # JSON is a strict YAML subset, so this validates syntax without adding a
    # parser dependency or invoking Docker/image pulls.
    return json.loads(COMPOSE_PATH.read_text(encoding="utf-8"))


def test_local_deploy_bundle_is_complete_and_offline_parseable() -> None:
    assert COMPOSE_PATH.is_file()
    assert (DEPLOY_ROOT / ".env.example").is_file()
    assert (DEPLOY_ROOT / "README.md").is_file()

    compose = _compose()

    assert compose["name"] == "bridle-local-langfuse"
    assert set(compose["services"]) == {
        "clickhouse",
        "minio",
        "minio-init",
        "postgres",
        "redis",
        "langfuse-worker",
        "langfuse-web",
    }


def test_versioned_deploy_bundle_is_not_git_ignored() -> None:
    for relative_path in (
        "deploy/langfuse/compose.yml",
        "deploy/langfuse/.env.example",
        "deploy/langfuse/README.md",
    ):
        result = subprocess.run(
            ["git", "check-ignore", "-q", relative_path],
            cwd=PROJECT_ROOT,
            check=False,
        )
        assert result.returncode == 1, f"deployment file is ignored: {relative_path}"


def test_every_image_is_versioned_and_never_pulled_implicitly() -> None:
    services = _compose()["services"]

    for service in services.values():
        image = service["image"]
        assert ":" in image.rsplit("/", maxsplit=1)[-1]
        assert not image.endswith(":latest")
        assert service["pull_policy"] == "never"

    assert services["langfuse-web"]["image"] == "docker.io/langfuse/langfuse:3"
    assert services["langfuse-worker"]["image"] == (
        "docker.io/langfuse/langfuse-worker:3"
    )


def test_only_langfuse_web_is_bound_and_it_is_loopback_only() -> None:
    services = _compose()["services"]

    assert services["langfuse-web"]["ports"] == [
        "127.0.0.1:${LANGFUSE_PORT:-3000}:3000"
    ]
    for name, service in services.items():
        if name != "langfuse-web":
            assert "ports" not in service


def test_all_persistent_bind_mounts_stay_under_d_drive_workspace_runtime() -> None:
    compose = _compose()
    services = compose["services"]
    volume_sources: list[str] = []
    for service in services.values():
        for volume in service.get("volumes", []):
            volume_sources.append(volume.split(":", maxsplit=1)[0])

    assert volume_sources
    assert all(
        source.startswith("../../.ai-dev-runtime/langfuse/")
        for source in volume_sources
    )
    assert "volumes" not in compose


def test_deploy_bundle_has_no_cloud_public_or_legacy_runtime_shortcuts() -> None:
    rendered = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (COMPOSE_PATH, DEPLOY_ROOT / ".env.example", DEPLOY_ROOT / "README.md")
    )

    assert "cloud.langfuse.com" not in rendered
    assert "0.0.0.0:3000" not in rendered
    assert ".ai-dev/langfuse" not in rendered
    assert "C:\\" not in rendered
    assert ":latest" not in rendered


def test_documentation_distinguishes_server_v3_from_python_sdk_v4() -> None:
    readme = (DEPLOY_ROOT / "README.md").read_text(encoding="utf-8")

    assert "Langfuse Server v3" in readme
    assert "Python SDK v4" in readme
    assert "langfuse>=4,<5" in readme
    assert "does not pull" in readme


def test_env_template_has_required_local_only_values_without_real_secrets() -> None:
    template = (DEPLOY_ROOT / ".env.example").read_text(encoding="utf-8")

    for key in (
        "LANGFUSE_PORT",
        "NEXTAUTH_SECRET",
        "SALT",
        "ENCRYPTION_KEY",
        "POSTGRES_PASSWORD",
        "CLICKHOUSE_PASSWORD",
        "REDIS_AUTH",
        "MINIO_ROOT_PASSWORD",
        "LANGFUSE_INIT_PROJECT_PUBLIC_KEY",
        "LANGFUSE_INIT_PROJECT_SECRET_KEY",
    ):
        assert f"{key}=" in template
    assert "replace-with-" in template
