---
title: "bridle frontend"
type: "reference"
status: "current"
source_path: "frontend/README.md"
source_sha256: "548105d5d8951516b0608132daf0e7604e6f7bbd373d5ee40735daa35178e400"
audience: "human"
tags: ["project-document", "human-readable"]
---
# bridle frontend

React + Vite + TypeScript desktop workspace for the bridle agent runtime.

## Dev

```bash
# 1) Start backend first
cd ../backend
D:\Bridle\.venv\Scripts\python.exe -m bridle.cli serve --workspace D:\path\to\workspace --port 8900

# 2) Start dev server
cd ../frontend
npm install
npm run dev
```

Vite proxies `/api/*` to `http://127.0.0.1:8900`. Minimum viewport: 1440 × 900.

## Build

```bash
npm run build
```
