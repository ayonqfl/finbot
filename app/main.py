#  finbot — FastAPI Application Entry Point

import asyncio

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import APP_TITLE, APP_VERSION
from app.core.database import check_db_connections, get_db_schema
from app.services.llm import check_llm
from app.api.chat import router as chat_router
from app.api.export import router as export_router

# App Init
app = FastAPI(
    title=APP_TITLE,
    version=APP_VERSION,
    description="Bangladesh OMS market & financial analysis chatbot — local LLM + PostgreSQL (stockdb, marketdb, chartdb, tick_chartdb)",
)

# CORS (open — R&D project, no auth)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# Routers
app.include_router(chat_router,   prefix="/chat",   tags=["Chat"])
app.include_router(export_router, prefix="/export",  tags=["Export"])

# Static Files (frontend)
app.mount("/static", StaticFiles(directory="frontend"), name="static")


@app.get("/health", tags=["System"])
async def health():
    dbs = await asyncio.to_thread(check_db_connections)
    llm_ok = await check_llm()
    core_ok = dbs.get("financial") == "ok" and dbs.get("market") == "ok"
    status = "ok" if (core_ok and llm_ok) else "degraded"

    return JSONResponse(content={
        "db": dbs.get("financial"),        # kept for backwards compatibility
        "databases": dbs,
        "llm": "ok" if llm_ok else "error",
        "status": status,
        "version": APP_VERSION,
    })


@app.get("/schema", tags=["System"])
async def schema(db: str = "financial"):
    if db not in ("financial", "market"):
        return JSONResponse(status_code=400, content={"status": "Error", "detail": "db must be financial or market"})
    data = await asyncio.to_thread(get_db_schema, db)
    return JSONResponse(content={"status": "Success", "db": db, "schema": data})


@app.get("/", include_in_schema=False)
async def root():
    return FileResponse("frontend/index.html")
