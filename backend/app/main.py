"""
FastAPI application entry point. Wires together all routers.

Run with:
    uvicorn app.main:app --reload
"""

import anyio
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.routers import games, genres_categories, companies, sales, auth, users
from app.services import scheduler_service


@asynccontextmanager
async def lifespan(app: FastAPI):
    # FastAPI runs sync (non-async) route functions in a background
    # threadpool. The default cap is ~40 threads, which becomes a
    # bottleneck under load when routes like register/login call
    # bcrypt (CPU-heavy, blocking). Raising it lets more requests be
    # processed in parallel instead of queueing.
    limiter = anyio.to_thread.current_default_thread_limiter()
    limiter.total_tokens = 100

    # Background jobs that keep the games database fresh while we run
    # (player snapshots + newly released games).
    scheduler_service.start()
    yield
    scheduler_service.stop()


app = FastAPI(
    title="Steam Game Info & Analytics API",
    version="0.1.0",
    lifespan=lifespan,
)

# The Next.js dev server runs on http://localhost:3000 and calls this API at
# http://localhost:8000 — browsers block cross-origin requests without CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(games.router)
app.include_router(genres_categories.router)
app.include_router(companies.router)
app.include_router(sales.router)
app.include_router(auth.router)
app.include_router(users.router)


@app.get("/")
def root():
    return {"status": "ok", "docs": "/docs"}