"""`roottrail-api`: the FastAPI application served by Uvicorn (port 8080 by default).

The API process serves the UI API, intake webhooks (with deduplication/correlation in the intake
transaction, which enqueues the investigation), Mattermost callbacks and `/mcp`. It never runs
investigations and never runs migrations. Routers are added by later tasks.
"""

import uvicorn
from fastapi import FastAPI

from roottrail_app.config import Settings


def create_app() -> FastAPI:
    """Build the FastAPI application (no interactive docs: nothing is fetched from outside)."""
    return FastAPI(title="RootTrail API", docs_url=None, redoc_url=None)


def main() -> None:
    settings = Settings()  # pyright: ignore[reportCallIssue] - fields come from the environment
    uvicorn.run(create_app(), host=settings.api.host, port=settings.api.port)


if __name__ == "__main__":
    main()
