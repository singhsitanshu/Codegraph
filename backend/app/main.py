"""ASGI entrypoint: application setup and the routers of every feature."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent import routes as agent_routes
from app.config import settings
from app.database.driver import close_neo4j_driver
from app.graph import routes as graph_routes
from app.graph.schema import initialize_database
from app.graph.writer import delete_all_repository_graphs
from app.handoff import routes as handoff_routes
from app.handoff.local_only import LocalOnlyMiddleware
from app.handoff.mcp_server import mcp_endpoint
from app.ingestion import routes as ingestion_routes
from app.webhooks import routes as webhook_routes


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Initialize Neo4j, clear stale session graphs, serve MCP, and clean up.

    The desktop app keeps its graphs, so a restart can restore them.
    """

    try:
        await initialize_database()
        if not graph_routes.is_desktop():
            await delete_all_repository_graphs()
        async with mcp_endpoint.run():
            yield
    finally:
        await close_neo4j_driver()


app = FastAPI(
    title="Code Knowledge Graph Agent API",
    version="1.0.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Added last to run first, before CORS answers a preflight.
app.add_middleware(LocalOnlyMiddleware, allowed_origins=settings.CORS_ORIGINS)
app.include_router(webhook_routes.router)
app.include_router(graph_routes.router)
app.include_router(agent_routes.router)
app.include_router(ingestion_routes.router)
app.include_router(handoff_routes.router)
app.add_route("/mcp", mcp_endpoint, include_in_schema=False)


@app.get("/health", tags=["health"])
async def health_check() -> dict[str, Literal["ok"]]:
    """Report process health without calling external dependencies."""

    return {"status": "ok"}
