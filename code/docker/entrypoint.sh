#!/bin/sh
set -eu

python - <<'PY'
import asyncio
import os
import sys

import asyncpg

url = os.environ.get("DATABASE_URL", "").strip()
if not url.startswith("postgresql+asyncpg://"):
    sys.exit("DATABASE_URL must use the postgresql+asyncpg driver")

dsn = "postgresql://" + url.removeprefix("postgresql+asyncpg://")

async def wait() -> None:
    last_error = None
    for _ in range(60):
        try:
            connection = await asyncpg.connect(dsn)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            await asyncio.sleep(1)
            continue
        await connection.close()
        return
    raise SystemExit(f"database is not ready: {last_error}")

asyncio.run(wait())
PY

alembic upgrade head
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
