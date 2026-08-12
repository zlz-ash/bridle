---
title: "Bridle"
type: "reference"
status: "current"
source_path: "README.md"
source_sha256: "2a57e94ef48d8a9cf17c34110898aedf198443e86f4c8fb45b39784308edf774"
audience: "human"
tags: ["project-document", "human-readable"]
---
# Bridle

Persistence-first project-map workspace runtime. Backend uses FastAPI and local SQLite project maps; frontend uses React, TypeScript, and Vite.

## Start

### Windows one-click

After the Python and frontend dependencies are installed and the required provider environment variables are configured, double-click `启动 Bridle.cmd` in the repository root. It starts the backend and frontend from the current checkout, waits for both health checks, and opens Bridle in an isolated Chrome app window (Edge is used as a fallback).

The launcher does not install packages or send a provider request. If port `8900` or `5173` is already occupied, it stops with a clear error and never terminates the existing process. Closing the app window stops only the backend and frontend processes created by that launch. Session state and stdout/stderr logs are written under `.ai-dev-runtime/startup/`.

The commands below remain available for manual startup and troubleshooting.

### Backend

Run these commands from the repository root:

```powershell
python -m pip install -e backend
bridle serve --workspace (Get-Location).Path --host 127.0.0.1 --port 8900 --no-reload
```

Default API: `http://127.0.0.1:8900/api/v1`.

`bridle serve` binds to `127.0.0.1` only and runs with `reload=False`. The API has no auth/authorization/CORS/transport contract, so non-loopback binds (`0.0.0.0`, `::`, private IPs, public hostnames) are refused with a non-zero exit code. Front the API with a reverse proxy that enforces auth before exposing it on a network.

Health check:

```powershell
curl http://127.0.0.1:8900/api/v1/health
```

### Frontend

```powershell
cd frontend
npm ci
npm run dev
```

The Vite dev server proxies `/api` to `http://127.0.0.1:8900`, so start the backend first.

Production build:

```powershell
cd frontend
npm run build
npm run preview
```

## Tests

Backend tests live in `backend/tests` and are discovered through `backend/pyproject.toml`.

```powershell
cd backend
python -m pytest
```

Frontend tests:

```powershell
cd frontend
npm test -- --run
```

## Current Layout

```text
backend/src/bridle/features/   Product-facing backend capabilities.
backend/src/bridle/agent/      Agent capabilities: memory, skills, context, tools, runtime, providers, safety.
frontend/src/                  React application.
```

Project documentation starts at [docs/README.md](docs/README.md). Detailed UI guidance is in [docs/project/design_guidelines.md](docs/project/design_guidelines.md).

## Observability

Langfuse SDK is pinned to v4 (`langfuse>=4,<5`). The adapter uses `start_observation` with explicit parent handles and does not open network sockets during startup checks.

```powershell
cd backend
python -m bridle obs check
```
