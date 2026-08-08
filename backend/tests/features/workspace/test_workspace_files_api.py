"""Workspace file read API tests."""
from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from bridle.api.errors import BridleError
from bridle.config import WorkspaceConfig
from bridle.features.workspace.files_controller import router as workspace_router


@pytest_asyncio.fixture
async def client(test_workspace: Path) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.state.workspace_config = WorkspaceConfig(test_workspace)

    @app.exception_handler(BridleError)
    async def _bridle_error_handler(_request: Request, exc: BridleError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.api_error.model_dump(exclude_none=True),
        )

    app.include_router(workspace_router, prefix="/api/v1")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_read_text_file_preserves_crlf(client: AsyncClient, test_workspace: Path) -> None:
    target = test_workspace / "src" / "crlf.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"print('hi')\r\n")

    response = await client.get("/api/v1/workspace/files", params={"path": "src/crlf.py"})
    assert response.status_code == 200
    assert response.json()["content"] == "print('hi')\r\n"


@pytest.mark.asyncio
async def test_read_text_file(client: AsyncClient, test_workspace: Path) -> None:
    target = test_workspace / "src" / "x.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("print('hi')\n", encoding="utf-8")

    response = await client.get("/api/v1/workspace/files", params={"path": "src/x.py"})
    assert response.status_code == 200
    body = response.json()
    assert body["path"] == "src/x.py"
    assert body["content"] == target.read_bytes().decode("utf-8")
    assert body["encoding"] == "utf-8"
    assert body["truncated"] is False


@pytest.mark.asyncio
async def test_path_traversal_forbidden(client: AsyncClient) -> None:
    response = await client.get("/api/v1/workspace/files", params={"path": "../etc/passwd"})
    assert response.status_code == 403
    assert response.json()["code"] == "path_outside_workspace"


@pytest.mark.asyncio
async def test_git_path_denied(client: AsyncClient, test_workspace: Path) -> None:
    git_head = test_workspace / ".git" / "HEAD"
    git_head.parent.mkdir(parents=True, exist_ok=True)
    git_head.write_text("ref: refs/heads/main\n", encoding="utf-8")

    response = await client.get("/api/v1/workspace/files", params={"path": ".git/HEAD"})
    assert response.status_code == 403
    assert response.json()["code"] == "path_denied"


@pytest.mark.asyncio
async def test_missing_file_404(client: AsyncClient) -> None:
    response = await client.get("/api/v1/workspace/files", params={"path": "missing.txt"})
    assert response.status_code == 404
    assert response.json()["code"] == "file_not_found"


@pytest.mark.asyncio
async def test_directory_returns_400(client: AsyncClient, test_workspace: Path) -> None:
    directory = test_workspace / "src"
    directory.mkdir(parents=True, exist_ok=True)
    response = await client.get("/api/v1/workspace/files", params={"path": "src"})
    assert response.status_code == 400
    assert response.json()["details"]["reason"] == "is_directory"


@pytest.mark.asyncio
async def test_large_file_413(client: AsyncClient, test_workspace: Path) -> None:
    target = test_workspace / "big.txt"
    target.write_bytes(b"x" * (1_100_000))
    response = await client.get("/api/v1/workspace/files", params={"path": "big.txt"})
    assert response.status_code == 413
    assert response.json()["details"]["size"] == 1_100_000


@pytest.mark.asyncio
async def test_binary_file_415(client: AsyncClient, test_workspace: Path) -> None:
    target = test_workspace / "bin.dat"
    target.write_bytes(b"\x00binary")
    response = await client.get("/api/v1/workspace/files", params={"path": "bin.dat"})
    assert response.status_code == 415
    assert response.json()["details"]["reason"] == "binary"
    assert "content" not in response.json()


@pytest.mark.asyncio
async def test_utf8_bom_stripped(client: AsyncClient, test_workspace: Path) -> None:
    target = test_workspace / "bom.txt"
    target.write_bytes("\ufeffhello".encode("utf-8"))
    response = await client.get("/api/v1/workspace/files", params={"path": "bom.txt"})
    assert response.status_code == 200
    assert response.json()["content"] == "hello"


@pytest.mark.asyncio
async def test_gbk_fallback_replace(client: AsyncClient, test_workspace: Path) -> None:
    target = test_workspace / "gbk.txt"
    target.write_bytes("中文".encode("gbk"))
    response = await client.get("/api/v1/workspace/files", params={"path": "gbk.txt"})
    assert response.status_code == 200
    assert response.json()["encoding"] == "utf-8-fallback-replace"
