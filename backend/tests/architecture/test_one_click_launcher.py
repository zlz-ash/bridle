from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ROOT_ENTRY = REPO_ROOT / "启动 Bridle.cmd"
LAUNCHER = REPO_ROOT / "scripts" / "bridle-app.ps1"
RETIRED_LAUNCHERS = (
    REPO_ROOT / "scripts" / "bridle-app.bat",
    REPO_ROOT / "scripts" / "bridle-app.vbs",
)

PORT_OWNER_CODE = """
import socket
import time

listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
listener.bind(("127.0.0.1", 0))
listener.listen()
print(listener.getsockname()[1], flush=True)
time.sleep(30)
"""

FAKE_BACKEND_CODE = """
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class ReadyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, _format, *args):
        return


def app():
    args = sys.argv[1:]
    Path(os.environ["FAKE_BACKEND_ARGV"]).write_text(
        json.dumps(args), encoding="utf-8"
    )
    port = int(args[args.index("--port") + 1])
    ThreadingHTTPServer(("127.0.0.1", port), ReadyHandler).serve_forever()
"""

FAKE_FRONTEND_CODE = """
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class ReadyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, _format, *args):
        return


args = sys.argv[1:]
Path(os.environ["FAKE_FRONTEND_ARGV"]).write_text(
    json.dumps(args), encoding="utf-8"
)
port = int(args[args.index("--port") + 1])
ThreadingHTTPServer(("127.0.0.1", port), ReadyHandler).serve_forever()
"""


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _port_is_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _stage_launcher_project(root: Path) -> dict[str, object]:
    scripts_dir = root / "scripts"
    backend_scripts = root / ".venv" / "Scripts"
    frontend_dir = root / "frontend"
    vite_dir = frontend_dir / "node_modules" / ".bin"
    fake_bin = root / ".test-bin"
    fake_package = root / ".test-pythonpath" / "bridle"
    for directory in (
        scripts_dir,
        backend_scripts,
        vite_dir,
        fake_bin,
        fake_package,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    entry = root / ROOT_ENTRY.name
    launcher = scripts_dir / LAUNCHER.name
    shutil.copy2(ROOT_ENTRY, entry)
    shutil.copy2(LAUNCHER, launcher)
    shutil.copy2(REPO_ROOT / ".venv" / "Scripts" / "bridle.exe", backend_scripts / "bridle.exe")
    (frontend_dir / "package.json").write_text("{}", encoding="utf-8")
    (vite_dir / "vite.cmd").write_text("@exit /b 97\n", encoding="ascii")
    (fake_package / "__init__.py").write_text("", encoding="ascii")
    (fake_package / "cli.py").write_text(FAKE_BACKEND_CODE, encoding="utf-8")

    frontend_helper = fake_bin / "frontend_server.py"
    frontend_helper.write_text(FAKE_FRONTEND_CODE, encoding="utf-8")
    npm = fake_bin / "npm.cmd"
    npm.write_text(
        '@echo off\n"%FAKE_PYTHON%" "%FAKE_FRONTEND_HELPER%" %*\n',
        encoding="ascii",
    )

    backend_argv = root / "backend-argv.json"
    frontend_argv = root / "frontend-argv.json"
    original_path = os.environ.get("PATH", "")
    env = dict(os.environ)
    for key in list(env):
        if key.casefold() == "path":
            del env[key]
    env.update(
        {
            "Path": f"{fake_bin}{os.pathsep}{original_path}",
            "PYTHONPATH": str(root / ".test-pythonpath"),
            "FAKE_BACKEND_ARGV": str(backend_argv),
            "FAKE_FRONTEND_ARGV": str(frontend_argv),
            "FAKE_FRONTEND_HELPER": str(frontend_helper),
            "FAKE_PYTHON": sys.executable,
            "BRIDLE_NO_PAUSE": "1",
        }
    )
    return {
        "entry": entry,
        "launcher": launcher,
        "backend_exe": backend_scripts / "bridle.exe",
        "npm": npm,
        "backend_argv": backend_argv,
        "frontend_argv": frontend_argv,
        "env": env,
    }


def _run_root_entry(
    entry: Path,
    *arguments: str,
    cwd: Path,
    env: dict[str, str],
    timeout: int = 20,
) -> subprocess.CompletedProcess[str]:
    comspec = os.environ.get("COMSPEC") or shutil.which("cmd.exe")
    assert comspec is not None
    command = [comspec, "/d", "/c", "call", str(entry), *arguments]
    # Windows descendants can briefly retain inherited pipe handles after the
    # launcher exits, which makes subprocess.run(capture_output=True) wait forever.
    with (
        tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=cwd) as stdout_file,
        tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=cwd) as stderr_file,
    ):
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            check=False,
            stdout=stdout_file,
            stderr=stderr_file,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
        stdout_file.seek(0)
        stderr_file.seek(0)
        return subprocess.CompletedProcess(
            completed.args,
            completed.returncode,
            stdout_file.read(),
            stderr_file.read(),
        )


def test_root_entry_delegates_to_one_relative_launcher() -> None:
    assert ROOT_ENTRY.is_file(), "根目录必须提供可双击的一键启动入口"
    entry = _read(ROOT_ENTRY).lower()

    assert "%~dp0scripts\\bridle-app.ps1" in entry
    assert "powershell.exe" in entry
    assert "executionpolicy bypass" in entry
    assert "%*" in entry
    assert "d:\\bridle" not in entry
    assert [path.name for path in RETIRED_LAUNCHERS if path.exists()] == []


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher contract")
def test_root_entry_validates_a_relocated_chinese_project_without_invoking_helpers(
    tmp_path: Path,
) -> None:
    root = tmp_path / "中文 空格工程"
    caller = tmp_path / "unrelated caller"
    caller.mkdir()
    staged = _stage_launcher_project(root)

    completed = _run_root_entry(
        staged["entry"],
        "-ValidateOnly",
        "-NoBrowser",
        cwd=caller,
        env=staged["env"],
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["project_root"] == str(root)
    assert payload["workspace"] == str(root)
    assert payload["log_root"] == str(root / ".ai-dev-runtime" / "startup")
    assert payload["backend_argv"] == [
        str(staged["backend_exe"]),
        "serve",
        "--workspace",
        str(root),
        "--host",
        "127.0.0.1",
        "--port",
        "8900",
        "--no-reload",
    ]
    assert payload["frontend_argv"] == [
        str(staged["npm"]),
        "run",
        "dev",
        "--",
        "--host",
        "127.0.0.1",
        "--port",
        "5173",
        "--strictPort",
    ]
    assert payload["starts_processes"] is False
    assert not staged["backend_argv"].exists()
    assert not staged["frontend_argv"].exists()
    assert not (root / ".ai-dev-runtime" / "startup").exists()


def test_launcher_uses_current_paths_and_refuses_foreign_port_owners() -> None:
    launcher = _read(LAUNCHER)
    lowered = launcher.lower()

    assert "$psscriptroot" in lowered
    assert ".ai-dev-runtime" in lowered
    assert "startup" in lowered
    assert "d:\\bridle" not in lowered
    assert "d:\\bridle-workspace" not in lowered
    assert "scripts\\.app-logs" not in lowered

    assert "backend_port_in_use" in lowered
    assert "frontend_port_in_use" in lowered
    assert "get-listeningpids" not in lowered
    assert "netstat" not in lowered
    assert "windowtitle" not in lowered

    assert "/api/v1/health" in lowered
    assert "--strictport" in lowered
    assert "stop-ownedprocesstree" in lowered


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher contract")
def test_validate_only_describes_launch_without_starting_processes(
    tmp_path: Path,
) -> None:
    launcher = _read(LAUNCHER)
    assert "ValidateOnly" in launcher, (
        "先要求安全验证模式存在，避免 RED 阶段执行旧启动器"
    )
    powershell = shutil.which("powershell.exe")
    assert powershell is not None

    before = {port: _port_is_open(port) for port in (8900, 5173)}
    completed = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(LAUNCHER),
            "-ValidateOnly",
            "-Workspace",
            str(REPO_ROOT),
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)

    assert payload["schema_version"] == 1
    assert payload["status"] == "validated"
    assert payload["starts_processes"] is False
    assert Path(payload["project_root"]) == REPO_ROOT
    assert Path(payload["workspace"]) == REPO_ROOT
    assert Path(payload["log_root"]) == REPO_ROOT / ".ai-dev-runtime" / "startup"
    assert payload["backend_argv"][1:] == [
        "serve",
        "--workspace",
        str(REPO_ROOT),
        "--host",
        "127.0.0.1",
        "--port",
        "8900",
        "--no-reload",
    ]
    assert payload["frontend_argv"][1:] == [
        "run",
        "dev",
        "--",
        "--host",
        "127.0.0.1",
        "--port",
        "5173",
        "--strictPort",
    ]
    assert {port: _port_is_open(port) for port in (8900, 5173)} == before


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher contract")
@pytest.mark.parametrize(
    ("occupied_side", "expected_code"),
    [
        ("backend", "backend_port_in_use"),
        ("frontend", "frontend_port_in_use"),
    ],
)
def test_validate_only_preserves_the_process_that_owns_an_occupied_port(
    occupied_side: str,
    expected_code: str,
) -> None:
    powershell = shutil.which("powershell.exe")
    assert powershell is not None
    owner = subprocess.Popen(
        [sys.executable, "-c", PORT_OWNER_CODE],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert owner.stdout is not None
        occupied_port = int(owner.stdout.readline().strip())
        assert _port_is_open(occupied_port)
        available_port = _available_port()
        backend_port = occupied_port if occupied_side == "backend" else available_port
        frontend_port = occupied_port if occupied_side == "frontend" else available_port
        completed = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(LAUNCHER),
                "-ValidateOnly",
                "-NoBrowser",
                "-BackendPort",
                str(backend_port),
                "-FrontendPort",
                str(frontend_port),
            ],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )

        assert completed.returncode == 1
        payload = json.loads(completed.stderr)
        assert payload["status"] == "invalid"
        assert payload["starts_processes"] is False
        assert payload["error_code"] == expected_code
        assert owner.poll() is None, "启动器不得终止占用端口的外部进程"
    finally:
        if owner.poll() is None:
            owner.terminate()
        owner.wait(timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher contract")
def test_exit_after_ready_executes_the_described_plan_and_cleans_owned_processes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "真实 启动工程"
    caller = tmp_path / "outside"
    caller.mkdir()
    staged = _stage_launcher_project(root)
    backend_port = _available_port()
    frontend_port = _available_port()
    while frontend_port == backend_port:
        frontend_port = _available_port()

    completed = _run_root_entry(
        staged["entry"],
        "-NoBrowser",
        "-ExitAfterReady",
        "-BackendPort",
        str(backend_port),
        "-FrontendPort",
        str(frontend_port),
        "-StartupTimeoutSeconds",
        "15",
        cwd=caller,
        env=staged["env"],
        timeout=25,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(staged["backend_argv"].read_text(encoding="utf-8")) == [
        "serve",
        "--workspace",
        str(root),
        "--host",
        "127.0.0.1",
        "--port",
        str(backend_port),
        "--no-reload",
    ]
    assert json.loads(staged["frontend_argv"].read_text(encoding="utf-8")) == [
        "run",
        "dev",
        "--",
        "--host",
        "127.0.0.1",
        "--port",
        str(frontend_port),
        "--strictPort",
    ]
    assert not _port_is_open(backend_port)
    assert not _port_is_open(frontend_port)
    sessions = list((root / ".ai-dev-runtime" / "startup").iterdir())
    assert len(sessions) == 1
    state = json.loads((sessions[0] / "state.json").read_text(encoding="utf-8-sig"))
    assert state["status"] == "stopped"
    assert state["failure_code"] is None


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher contract")
@pytest.mark.parametrize(
    ("state_payload", "should_block"),
    [
        ({"status": "running", "launcher_pid": os.getpid()}, True),
        ({"status": "running", "launcher_pid": 2_147_483_000}, False),
        ("{not-json", False),
    ],
)
def test_launcher_blocks_only_a_live_same_project_instance_before_starting_processes(
    tmp_path: Path,
    state_payload: dict[str, object] | str,
    should_block: bool,
) -> None:
    root = tmp_path / "single-instance-project"
    caller = tmp_path / "outside"
    caller.mkdir()
    staged = _stage_launcher_project(root)
    previous_session = root / ".ai-dev-runtime" / "startup" / "previous-session"
    previous_session.mkdir(parents=True)
    state_file = previous_session / "state.json"
    if isinstance(state_payload, str):
        state_file.write_text(state_payload, encoding="utf-8")
    else:
        state_file.write_text(
            json.dumps({
                **state_payload,
                "project_root": str(root),
                "workspace": str(root),
            }),
            encoding="utf-8",
        )

    backend_port = _available_port()
    frontend_port = _available_port()
    while frontend_port == backend_port:
        frontend_port = _available_port()
    completed = _run_root_entry(
        staged["entry"],
        "-ValidateOnly",
        "-NoBrowser",
        "-BackendPort",
        str(backend_port),
        "-FrontendPort",
        str(frontend_port),
        cwd=caller,
        env=staged["env"],
        timeout=10,
    )

    if should_block:
        assert completed.returncode == 1
        assert "duplicate_launch_blocked" in completed.stdout + completed.stderr
    else:
        assert completed.returncode == 0, completed.stderr
    assert not staged["backend_argv"].exists()
    assert not staged["frontend_argv"].exists()


def test_documentation_and_pipeline_make_one_click_start_reproducible() -> None:
    readme = _read(REPO_ROOT / "README.md")
    runbook = _read(REPO_ROOT / "docs" / "project" / "runbook.md")
    catalog = json.loads(_read(REPO_ROOT / "pipeline-commands.json"))

    readme_start = readme.split("## Start", 1)[1].split("## Tests", 1)[0]
    runbook_start = runbook.split("## 3. 启动", 1)[1].split("## 4. 健康检查", 1)[0]
    assert readme_start.index("启动 Bridle.cmd") < readme_start.index("### Backend")
    assert "D:\\Bridle" not in readme_start
    assert "starts the backend and frontend" in readme_start
    assert "never terminates the existing process" in readme_start
    assert ".ai-dev-runtime/startup/" in readme_start
    assert runbook_start.index("启动 Bridle.cmd") < runbook_start.index("### 手工启动")
    assert "D:\\代码仓\\Bridle-dev" not in runbook_start
    assert "只停止本次启动的后端和前端" in runbook_start
    assert ".ai-dev-runtime/startup/<会话编号>/" in runbook_start

    command = catalog["commands"]["b09-one-click-launcher-tests"]
    assert command == {
        "argv": [
            "{python}",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--basetemp=.ai-dev-runtime/pytest/b09-one-click-launcher-tests",
            "backend/tests/architecture/test_one_click_launcher.py",
        ],
        "dependencies": [],
        "stages": ["green-tests", "targeted-tests", "local-verification"],
    }
    assert catalog["commands"]["b09-one-click-launcher-lint"] == {
        "argv": [
            "{python}",
            "-m",
            "ruff",
            "check",
            "backend/tests/architecture/test_one_click_launcher.py",
        ],
        "dependencies": ["b09-one-click-launcher-tests"],
        "stages": ["lint", "local-verification"],
    }
