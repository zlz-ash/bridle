"""Tests for image identity resolution."""
from __future__ import annotations

from bridle.agent.container import image_identity


def test_resolve_image_identity_is_not_cached(monkeypatch) -> None:
    calls = {"count": 0}
    first_digest = f"sha256:{'a' * 64}"
    second_digest = f"sha256:{'b' * 64}"

    class Result:
        returncode = 0
        stdout = first_digest + "\n"
        stderr = ""

    def fake_run(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return Result()
        result = Result()
        result.stdout = second_digest + "\n"
        return result

    monkeypatch.setattr(image_identity.subprocess, "run", fake_run)
    first = image_identity.resolve_image_identity(first_digest)
    second = image_identity.resolve_image_identity(first_digest)
    assert first != second
    assert calls["count"] == 2
