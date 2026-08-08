#!/usr/bin/env python3
"""Per-run isolated Docker daemon lifecycle for candidate workers."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger("bridle.isolated_docker")
INNER_CANDIDATE_ROOT = "/bridle-candidate"
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_IMMUTABLE_IMAGE_REF = re.compile(
    r"^(?:sha256:[0-9a-fA-F]{64}|\S+@sha256:[0-9a-fA-F]{64})$"
)
_FULL_CONTAINER_ID = re.compile(r"^[0-9a-f]{64}$")


class IsolatedDockerError(RuntimeError):
    def __init__(self, error_code: str, *, detail: str = "") -> None:
        self.error_code = error_code
        self.detail = detail
        super().__init__(detail or error_code)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(metadata.st_mode):
        return True
    attributes = getattr(metadata, "st_file_attributes", 0)
    return bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT)


def _run(args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _required_image_ref(env_name: str) -> str:
    reference = os.environ.get(env_name, "").strip()
    if not reference:
        LOGGER.error("isolated_docker_image_reference_missing env=%s", env_name)
        raise IsolatedDockerError("isolated_docker_image_reference_missing", detail=env_name)
    if not _IMMUTABLE_IMAGE_REF.fullmatch(reference):
        LOGGER.error(
            "isolated_docker_image_reference_not_immutable env=%s reference=%s",
            env_name,
            reference,
        )
        raise IsolatedDockerError(
            "isolated_docker_image_reference_not_immutable",
            detail=f"{env_name}:{reference}",
        )
    return reference


def _candidate_bind_mounts(host_candidate: str) -> list[str]:
    """Expose the host checkout inside DinD at a fixed inner root (nested bind-safe)."""
    return [
        "--mount",
        f"type=bind,source={host_candidate},target={INNER_CANDIDATE_ROOT},bind-propagation=rshared",
    ]


def _ensure_candidate_mount_propagation(*, dind_name: str) -> None:
    for flag in ("--make-rshared", "--make-shared"):
        result = _run(
            ["docker", "exec", dind_name, "mount", flag, INNER_CANDIDATE_ROOT],
            timeout=30,
        )
        if result.returncode == 0:
            LOGGER.info("isolated_docker_candidate_mount_propagation flag=%s", flag)
            return
    LOGGER.warning(
        "isolated_docker_candidate_mount_propagation_failed detail=%s",
        (result.stderr or result.stdout or "mount propagation failed").strip(),
    )


def _host_prepare_candidate_mount(candidate_host_root: Path) -> None:
    if not hasattr(os, "getuid"):
        return
    candidate = candidate_host_root.resolve()
    for path in (candidate, candidate.parent):
        share = _run(["mount", "--make-shared", str(path)], timeout=30)
        if share.returncode == 0:
            LOGGER.info("isolated_docker_host_shared path=%s", path)
            return
    LOGGER.warning(
        "isolated_docker_host_shared_failed path=%s detail=%s",
        candidate,
        (share.stderr or share.stdout or "mount --make-shared failed").strip(),
    )


def _write_setup_transcript(payload: dict[str, str]) -> None:
    raw = os.environ.get("BRIDLE_DOCKER_EVIDENCE_DIR", "").strip()
    if not raw:
        return
    path = Path(raw) / "isolated-setup-transcript.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def _staging_tar_path(suffix: str) -> Path:
    """Resolve a run-scoped tar path under an explicitly allowed directory.

    Never fall back to system tempfile: on Windows that lands on C: drive, and
    on Linux it may land outside the workspace/runner-temp boundary the harness
    is allowed to write. Fail closed if no allowed root is configured.
    """
    for key in ("BRIDLE_STAGING_ROOT", "BRIDLE_RUNNER_TEMP", "RUNNER_TEMP", "TMPDIR"):
        root = os.environ.get(key, "").strip()
        if root:
            staging = Path(root)
            if _is_link_or_reparse(staging):
                raise IsolatedDockerError("isolated_docker_staging_root_link_rejected", detail=str(staging))
            staging.mkdir(parents=True, exist_ok=True)
            return staging / f"bridle-review-{uuid.uuid4().hex[:12]}{suffix}"
    raise IsolatedDockerError(
        "isolated_docker_staging_root_missing",
        detail="set BRIDLE_STAGING_ROOT/RUNNER_TEMP/TMPDIR to an allowed directory",
    )


def start_isolated_daemon(
    *,
    run_id: str | None = None,
    candidate_host_root: Path | None = None,
) -> tuple[str, str, str, str, str]:
    dind_image = _required_image_ref("BRIDLE_DIND_IMAGE")
    owner = run_id or uuid.uuid4().hex[:12]
    network = f"bridle-net-{owner}"
    dind_name = f"bridle-dind-{owner}"
    create_net = _run(["docker", "network", "create", network])
    if create_net.returncode != 0:
        raise IsolatedDockerError("isolated_docker_network_create_failed", detail=create_net.stderr.strip())
    volume_args: list[str] = []
    if candidate_host_root is not None:
        _host_prepare_candidate_mount(candidate_host_root)
        host_candidate = str(candidate_host_root.resolve())
        volume_args.extend(_candidate_bind_mounts(host_candidate))
    create_dind = _run(
        [
            "docker",
            "run",
            "--pull",
            "never",
            "-d",
            "--name",
            dind_name,
            "--network",
            network,
            "--privileged",
            *volume_args,
            "-e",
            "DOCKER_TLS_CERTDIR=",
            dind_image,
            "dockerd",
            "--storage-driver=vfs",
            "--host=unix:///var/run/docker.sock",
            "--host=tcp://0.0.0.0:2375",
        ],
        timeout=120,
    )
    dind_container_id = next(
        (
            line.strip()
            for line in (create_dind.stdout or "").splitlines()
            if _FULL_CONTAINER_ID.fullmatch(line.strip())
        ),
        None,
    )
    if create_dind.returncode != 0:
        if dind_container_id is not None:
            stop_isolated_daemon(
                network=network,
                dind_name=dind_name,
                dind_container_id=dind_container_id,
            )
        else:
            _run(["docker", "network", "rm", network])
        raise IsolatedDockerError("isolated_docker_dind_start_failed", detail=create_dind.stderr.strip())
    if not dind_container_id:
        _run(["docker", "network", "rm", network])
        raise IsolatedDockerError("isolated_docker_dind_id_unresolved", detail=dind_name)
    try:
        ready = False
        for _ in range(60):
            probe = _run(["docker", "exec", dind_container_id, "docker", "info"], timeout=15)
            if probe.returncode == 0:
                ready = True
                break
            time.sleep(1.0)
        if not ready:
            raise IsolatedDockerError("isolated_docker_dind_not_ready", detail=dind_name)

        actual_container_id = _resolve_container_id(dind_name)
        if actual_container_id is None:
            raise IsolatedDockerError("isolated_docker_dind_id_unresolved", detail=dind_name)
        if actual_container_id != dind_container_id:
            raise IsolatedDockerError(
                "isolated_docker_dind_identity_mismatch",
                detail=f"expected={dind_container_id} actual={actual_container_id}",
            )
        if candidate_host_root is not None:
            _ensure_candidate_mount_propagation(dind_name=dind_name)
        worker_docker_host = f"tcp://{dind_name}:2375"
        controller_docker_host = _resolve_dind_controller_endpoint(
            dind_name=dind_name,
            network=network,
        )
        LOGGER.info(
            "isolated_docker_started network=%s dind=%s worker_host=%s controller_host=%s container_id=%s",
            network,
            dind_name,
            worker_docker_host,
            controller_docker_host,
            dind_container_id,
        )
        return worker_docker_host, controller_docker_host, network, dind_name, dind_container_id
    except Exception:
        cleanup = stop_isolated_daemon(
            network=network,
            dind_name=dind_name,
            dind_container_id=dind_container_id,
        )
        if not cleanup.ok:
            LOGGER.error(
                "isolated_docker_start_cleanup_incomplete dind=%s container_id=%s failures=%s",
                dind_name,
                dind_container_id,
                cleanup.failures,
            )
        raise


def _resolve_dind_controller_endpoint(*, dind_name: str, network: str) -> str:
    """Resolve the DinD container IP on its network so the host controller can reach it without DNS."""
    inspect = _run(
        ["docker", "inspect", "--type", "container", dind_name],
        timeout=30,
    )
    if inspect.returncode != 0:
        raise IsolatedDockerError(
            "isolated_docker_endpoint_resolve_failed",
            detail=(inspect.stderr or inspect.stdout or "docker inspect failed").strip(),
        )
    try:
        payload = json.loads(inspect.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise IsolatedDockerError(
            "isolated_docker_endpoint_resolve_failed",
            detail=f"inspect json parse error: {exc}",
        ) from exc
    if not isinstance(payload, list) or not payload:
        raise IsolatedDockerError(
            "isolated_docker_endpoint_resolve_failed",
            detail=f"dind={dind_name} inspect returned no payload",
        )
    networks = (payload[0] or {}).get("NetworkSettings", {}).get("Networks", {}) or {}
    entry = networks.get(network)
    ip = ""
    if entry is None:
        for name, cfg in networks.items():
            if cfg and cfg.get("IPAddress"):
                ip = str(cfg.get("IPAddress") or "").strip()
                break
    else:
        ip = str(entry.get("IPAddress") or "").strip()
    if not ip:
        raise IsolatedDockerError(
            "isolated_docker_endpoint_resolve_failed",
            detail=f"dind={dind_name} network={network} no ip",
        )
    return f"tcp://{ip}:2375"


def stop_isolated_daemon(*, network: str, dind_name: str, dind_container_id: str | None = None) -> DaemonCleanupResult:
    """Stop and remove the DinD container and its network, verifying identity before acting."""
    failures: list[str] = []
    identity_verified = False

    actual_container_id = _resolve_container_id(dind_name)
    if dind_container_id is None or not _FULL_CONTAINER_ID.fullmatch(dind_container_id):
        failures.append(f"dind_expected_identity_missing_or_invalid name={dind_name}")
    elif actual_container_id is None:
        failures.append(f"dind_identity_missing name={dind_name} expected={dind_container_id}")
    elif actual_container_id != dind_container_id:
        failures.append(
            f"dind_identity_mismatch name={dind_name} expected={dind_container_id} actual={actual_container_id}"
        )
        LOGGER.error(
            "isolated_docker_identity_mismatch name=%s expected=%s actual=%s",
            dind_name,
            dind_container_id,
            actual_container_id,
        )
    else:
        identity_verified = True

    stop_ok = True
    rm_ok = True
    if identity_verified:
        assert dind_container_id is not None
        stop = _run(["docker", "stop", "-t", "5", dind_container_id], timeout=30)
        stop_ok = stop.returncode == 0
        if not stop_ok:
            failures.append(f"stop_failed detail={(stop.stderr or stop.stdout or '').strip()}")
            LOGGER.warning("isolated_docker_stop_failed name=%s detail=%s", dind_name, (stop.stderr or '').strip())
        rm = _run(["docker", "rm", dind_container_id], timeout=30)
        rm_ok = rm.returncode == 0 or "No such container" in (rm.stderr or "")
        if not rm_ok:
            failures.append(f"rm_failed detail={(rm.stderr or rm.stdout or '').strip()}")
            LOGGER.warning("isolated_docker_remove_failed name=%s detail=%s", dind_name, (rm.stderr or '').strip())
    else:
        stop_ok = False
        rm_ok = False

    net_rm = _run(["docker", "network", "rm", network], timeout=30)
    net_rm_ok = net_rm.returncode == 0 or "No such network" in (net_rm.stderr or "")
    if not net_rm_ok:
        failures.append(f"net_rm_failed detail={(net_rm.stderr or net_rm.stdout or '').strip()}")
        LOGGER.warning("isolated_docker_network_remove_failed name=%s detail=%s", network, (net_rm.stderr or '').strip())

    result = DaemonCleanupResult(
        dind_name=dind_name,
        network=network,
        dind_container_id=dind_container_id,
        identity_verified=identity_verified,
        stop_ok=stop_ok,
        rm_ok=rm_ok,
        net_rm_ok=net_rm_ok,
        failures=failures,
    )
    level = LOGGER.info if not failures else LOGGER.warning
    level(
        "isolated_docker_cleanup dind=%s network=%s identity_verified=%s stop=%s rm=%s net_rm=%s failures=%d",
        dind_name,
        network,
        identity_verified,
        stop_ok,
        rm_ok,
        net_rm_ok,
        len(failures),
    )
    return result


@dataclass(frozen=True)
class DaemonCleanupResult:
    dind_name: str
    network: str
    dind_container_id: str | None
    identity_verified: bool
    stop_ok: bool
    rm_ok: bool
    net_rm_ok: bool
    failures: list[str]

    @property
    def ok(self) -> bool:
        return self.identity_verified and self.stop_ok and self.rm_ok and self.net_rm_ok and not self.failures


def _resolve_container_id(name: str) -> str | None:
    inspect = _run(["docker", "inspect", "--type", "container", name], timeout=15)
    if inspect.returncode != 0:
        return None
    try:
        payload = json.loads(inspect.stdout or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, list) or not payload:
        return None
    raw = str((payload[0] or {}).get("Id") or "").strip()
    return raw if _FULL_CONTAINER_ID.fullmatch(raw) else None


def _normalize_image_id(raw: str) -> str:
    text = raw.strip()
    if text.startswith("sha256:"):
        return text
    if len(text) == 64 and all(ch in "0123456789abcdef" for ch in text):
        return f"sha256:{text}"
    return text


def _parse_docker_load_id(output: str) -> str | None:
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("Loaded image ID:"):
            return _normalize_image_id(line.removeprefix("Loaded image ID:").strip())
    return None


def _is_image_digest(value: str) -> bool:
    normalized = _normalize_image_id(value)
    return normalized.startswith("sha256:") and len(normalized) == 71


def import_host_image_to_dind(
    *,
    dind_name: str,
    image_ref: str,
    expected_digest: str | None = None,
) -> str:
    host_inspect = _run(["docker", "image", "inspect", "-f", "{{.Id}}", image_ref], timeout=60)
    if host_inspect.returncode != 0:
        raise IsolatedDockerError(
            "isolated_docker_image_save_failed",
            detail=(host_inspect.stderr or host_inspect.stdout or "host inspect failed").strip(),
        )
    host_digest = _normalize_image_id((host_inspect.stdout or "").strip())
    if expected_digest and _normalize_image_id(expected_digest) != host_digest:
        raise IsolatedDockerError(
            "isolated_docker_image_digest_mismatch",
            detail=f"expected={expected_digest} host={host_digest}",
        )

    tar_path = _staging_tar_path(".tar")
    loaded_from_output: str | None = None
    try:
        save = _run(["docker", "save", "-o", str(tar_path), image_ref], timeout=600)
        if save.returncode != 0:
            raise IsolatedDockerError(
                "isolated_docker_image_save_failed",
                detail=(save.stderr or save.stdout or "docker save failed").strip(),
            )
        if not tar_path.is_file() or tar_path.stat().st_size == 0:
            raise IsolatedDockerError(
                "isolated_docker_image_save_failed",
                detail=f"saved tar missing or empty path={tar_path}",
            )
        with tar_path.open("rb") as tar_handle:
            load = subprocess.run(
                ["docker", "exec", "-i", dind_name, "docker", "load"],
                stdin=tar_handle,
                capture_output=True,
                timeout=600,
                check=False,
            )
        if load.returncode != 0:
            raise IsolatedDockerError(
                "isolated_docker_image_load_failed",
                detail=(load.stderr or load.stdout or b"docker load failed")
                .decode("utf-8", errors="replace")
                .strip(),
            )
        loaded_from_output = _parse_docker_load_id(
            f"{(load.stdout or b'').decode('utf-8', errors='replace')}\n"
            f"{(load.stderr or b'').decode('utf-8', errors='replace')}"
        )
        if (
            loaded_from_output
            and _is_image_digest(loaded_from_output)
            and loaded_from_output != host_digest
        ):
            raise IsolatedDockerError(
                "isolated_docker_loaded_digest_mismatch",
                detail=f"host={host_digest} loaded={loaded_from_output} image={image_ref}",
            )
    finally:
        try:
            tar_path.unlink(missing_ok=True)
        except OSError:
            pass

    inspect = _run(
        ["docker", "exec", dind_name, "docker", "image", "inspect", "-f", "{{.Id}}", image_ref],
        timeout=60,
    )
    if inspect.returncode != 0:
        tag_source = loaded_from_output or host_digest
        tag = _run(
            ["docker", "exec", dind_name, "docker", "tag", tag_source, image_ref],
            timeout=30,
        )
        if tag.returncode != 0:
            raise IsolatedDockerError(
                "isolated_docker_image_inspect_failed",
                detail=(inspect.stderr or inspect.stdout or tag.stderr or "tag failed").strip(),
            )
        inspect = _run(
            ["docker", "exec", dind_name, "docker", "image", "inspect", "-f", "{{.Id}}", image_ref],
            timeout=60,
        )
        if inspect.returncode != 0:
            raise IsolatedDockerError(
                "isolated_docker_image_inspect_failed",
                detail=(inspect.stderr or inspect.stdout or "inspect after retag failed").strip(),
            )
    loaded_digest = _normalize_image_id((inspect.stdout or "").strip())
    if loaded_digest != host_digest:
        raise IsolatedDockerError(
            "isolated_docker_loaded_digest_mismatch",
            detail=f"host={host_digest} inner={loaded_digest} image={image_ref}",
        )
    LOGGER.info(
        "isolated_docker_image_imported dind=%s image=%s digest=%s",
        dind_name,
        image_ref,
        loaded_digest,
    )
    return loaded_digest


def verify_worker_docker_access(
    *,
    dind_name: str,
    network: str,
    image_ref: str,
    worker_image: str,
    candidate_host_root: Path | None = None,
) -> None:
    docker_host = f"tcp://{dind_name}:2375"
    inner_info = _run(["docker", "exec", dind_name, "docker", "info"], timeout=120)
    if inner_info.returncode != 0:
        raise IsolatedDockerError(
            "isolated_docker_inner_daemon_unreachable",
            detail=(inner_info.stderr or inner_info.stdout or "inner docker info failed").strip(),
        )
    inspect = _run(
        ["docker", "exec", dind_name, "docker", "image", "inspect", "-f", "{{.Id}}", image_ref],
        timeout=60,
    )
    if inspect.returncode != 0:
        raise IsolatedDockerError(
            "isolated_docker_review_image_missing",
            detail=(inspect.stderr or inspect.stdout or f"missing image {image_ref}").strip(),
        )
    if candidate_host_root is not None:
        probe_root = candidate_host_root / ".bridle-dind-bind-probe"
        for subdir in ("project", "baseline", "contracts", "output", "diagnostics"):
            (probe_root / subdir).mkdir(parents=True, exist_ok=True)
        (probe_root / "project" / "marker.txt").write_text("ok\n", encoding="utf-8")
        probe_base = f"{INNER_CANDIDATE_ROOT}/.bridle-dind-bind-probe"
        deep_probe = f"{INNER_CANDIDATE_ROOT}/backend/.bridle-dind-bind-probe-deep"
        deep_host = candidate_host_root / "backend" / ".bridle-dind-bind-probe-deep" / "project"
        deep_host.mkdir(parents=True, exist_ok=True)
        (deep_host / "marker.txt").write_text("deep\n", encoding="utf-8")
        try:
            bind_probe = _run(
                [
                    "docker",
                    "exec",
                    dind_name,
                    "docker",
                    "create",
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--read-only",
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,size=64m",
                    "--user",
                    "1000",
                    "--mount",
                    f"type=bind,src={probe_base}/project,dst=/workspace/project",
                    "--mount",
                    f"type=bind,src={probe_base}/baseline,dst=/workspace/baseline,readonly",
                    "--mount",
                    f"type=bind,src={probe_base}/contracts,dst=/workspace/contracts,readonly",
                    "--mount",
                    f"type=bind,src={probe_base}/output,dst=/workspace/output",
                    "--mount",
                    f"type=bind,src={probe_base}/diagnostics,dst=/workspace/diagnostics",
                    image_ref,
                    "python",
                    "-m",
                    "bridle.agent.container.entrypoint",
                    "--keep-alive",
                ],
                timeout=120,
            )
            if bind_probe.returncode != 0:
                raise IsolatedDockerError(
                    "isolated_docker_bind_mount_probe_failed",
                    detail=(bind_probe.stderr or bind_probe.stdout or "bind create failed").strip(),
                )
            container_id = (bind_probe.stdout or "").strip()
            if container_id:
                _run(["docker", "exec", dind_name, "docker", "rm", container_id], timeout=60)
            deep_probe_run = _run(
                [
                    "docker",
                    "exec",
                    dind_name,
                    "docker",
                    "create",
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "--mount",
                    f"type=bind,src={deep_probe}/project,dst=/workspace/project",
                    image_ref,
                    "true",
                ],
                timeout=120,
            )
            if deep_probe_run.returncode != 0:
                raise IsolatedDockerError(
                    "isolated_docker_deep_bind_probe_failed",
                    detail=(deep_probe_run.stderr or deep_probe_run.stdout or "deep bind create failed").strip(),
                )
            deep_container_id = (deep_probe_run.stdout or "").strip()
            if deep_container_id:
                _run(["docker", "exec", dind_name, "docker", "rm", deep_container_id], timeout=60)
        finally:
            shutil.rmtree(probe_root, ignore_errors=True)
            shutil.rmtree(deep_host.parent, ignore_errors=True)
    worker_probe_name = f"bridle-dind-worker-probe-{uuid.uuid4().hex[:12]}"
    worker_probe_args = [
        "docker",
        "run",
        "--pull",
        "never",
        "--rm",
        "--name",
        worker_probe_name,
        "--network",
        network,
    ]
    if candidate_host_root is not None:
        host_candidate = str(candidate_host_root.resolve())
        worker_probe_args.extend(
            [
                "--mount",
                f"type=bind,source={host_candidate},target={INNER_CANDIDATE_ROOT},bind-propagation=rshared",
            ]
        )
    else:
        worker_probe_args.extend(["--volumes-from", f"{dind_name}:rw"])
    run_uid = os.getuid() if hasattr(os, "getuid") else 1000
    run_gid = os.getgid() if hasattr(os, "getgid") else 1000
    worker_probe = _run(
        [
            *worker_probe_args,
            "-u",
            f"{run_uid}:{run_gid}",
            "-e",
            f"DOCKER_HOST={docker_host}",
            worker_image,
            "docker",
            "info",
        ],
        timeout=120,
    )
    if worker_probe.returncode != 0:
        raise IsolatedDockerError(
            "isolated_docker_worker_network_unreachable",
            detail=(worker_probe.stderr or worker_probe.stdout or "worker docker info failed").strip(),
        )
    LOGGER.info(
        "isolated_docker_worker_access_verified network=%s dind=%s image=%s digest=%s",
        network,
        dind_name,
        image_ref,
        (inspect.stdout or "").strip(),
    )
