"""`uv run python -m app` starts the API on PORT (4003 by default)."""

from __future__ import annotations

import uvicorn

from app.core.config import get_settings


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0" if settings.is_production else "127.0.0.1",  # noqa: S104 - containers bind all interfaces
        port=settings.port,
        proxy_headers=True,
        log_config=None,
        # On Windows, asyncio's Server.wait_closed() can wait forever for a client connection that
        # was reset. The cap makes Ctrl+C always reach the lifespan shutdown, which stops the
        # embedded PostgreSQL cleanly.
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    main()
