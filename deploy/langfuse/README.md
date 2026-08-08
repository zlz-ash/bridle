# Local Langfuse deployment

This bundle runs Langfuse Server v3 on the loopback interface for Bridle.
The application dependency is the separate Python SDK v4 line
`langfuse>=4,<5`; the server and SDK version numbers are not the same release
line.

The compose document uses pinned non-`latest` tags and `pull_policy: never`.
Running it does not pull images. Load the approved images into the local Docker
engine through your offline image-transfer process before starting the stack.
No Bridle command in this repository downloads these images.

## Configure

1. Copy `.env.example` to `.env` in this directory.
2. Replace every `replace-with-...` value. Keep this `.env` file local; it is
   ignored by the repository.
3. Validate without starting containers or contacting a registry:
   `docker compose --env-file .env -f compose.yml config`.
4. Start only after all pinned images have been loaded locally:
   `docker compose --env-file .env -f compose.yml up -d`.

The only host port is Langfuse Web on
`127.0.0.1:${LANGFUSE_PORT:-3000}`. PostgreSQL, ClickHouse, Redis, and MinIO
remain on the private compose network. Telemetry is disabled.

All persistent bind data is relative to the repository root under
`.ai-dev-runtime/langfuse/`. Nothing is stored under `.ai-dev/` or on the C
drive when this D-drive workspace is used.

## Connect Bridle

Use the same project keys configured in `.env`:

```text
BRIDLE_OBSERVABILITY_MODE=local_langfuse
LANGFUSE_HOST=http://127.0.0.1:3000
LANGFUSE_PUBLIC_KEY=<local project public key>
LANGFUSE_SECRET_KEY=<local project secret key>
BRIDLE_OBSERVABILITY_OUTBOX_PATH=.ai-dev-runtime/observability/trace-outbox.sqlite3
```

Then run `bridle obs check`. It exits successfully only after the local server
is ready, the test trace and generation have flushed, the complete trace tree
is queryable, its remote observation count matches the local SQLite count, and
the local outbox has no pending rows.
