"""Resolve immutable container image identity."""
from __future__ import annotations

import logging
import re
import subprocess

logger = logging.getLogger("bridle")

_IMAGE_ID_PATTERN = re.compile(r"^sha256:[0-9a-fA-F]{64}$")
_NAMED_DIGEST_PATTERN = re.compile(r"^\S+@sha256:[0-9a-fA-F]{64}$")


def require_immutable_image_reference(image: str) -> str:
    """Return a local image ID or named digest and reject all mutable tags."""
    reference = image.strip()
    if _IMAGE_ID_PATTERN.fullmatch(reference) or _NAMED_DIGEST_PATTERN.fullmatch(reference):
        return reference
    logger.info(
        "container_image_reference_rejected",
        extra={
            "action": "container_image_reference_rejected",
            "status": "rejected",
            "error_code": "container_image_reference_not_immutable",
            "detail": {"reference": reference},
        },
    )
    raise ValueError("container_image_reference_not_immutable")


def resolve_image_identity(image: str) -> str:
    """Resolve a pinned local image to its immutable image ID, without pulling."""
    reference = require_immutable_image_reference(image)
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", "-f", "{{.Id}}", reference],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.info(
            "container_image_identity_unresolved",
            extra={
                "action": "container_image_identity_unresolved",
                "status": "failed",
                "error_code": "container_image_identity_unresolved",
                "detail": {"reference": reference, "error": type(exc).__name__},
            },
        )
        raise RuntimeError("container_image_identity_unresolved") from exc
    digest = result.stdout.strip()
    if result.returncode != 0 or not _IMAGE_ID_PATTERN.fullmatch(digest):
        logger.info(
            "container_image_identity_unresolved",
            extra={
                "action": "container_image_identity_unresolved",
                "status": "failed",
                "error_code": "container_image_identity_unresolved",
                "detail": {
                    "reference": reference,
                    "exit_code": result.returncode,
                    "stderr": getattr(result, "stderr", "")[-2000:],
                },
            },
        )
        raise RuntimeError("container_image_identity_unresolved")
    logger.info(
        "container_image_identity_resolved",
        extra={
            "action": "container_image_identity_resolved",
            "status": "completed",
            "detail": {"reference": reference, "image_id": digest},
        },
    )
    return digest
