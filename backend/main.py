import asyncio

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import config
from services.mongodb import create_indexes, get_async_db
from routes.upload import router as upload_router
from routes.invoices import router as invoices_router
from routes.review import router as review_router
from routes.export import router as export_router
from routes.analytics import router as analytics_router
from routes.po import router as po_router

app = FastAPI(
    title="InvoiceIQ API v2",
    description="AI-powered invoice processing — LangGraph + Gemini Flash-Lite",
    version="2.1.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[config.FRONTEND_URL, "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(upload_router)
app.include_router(invoices_router)
app.include_router(review_router)
app.include_router(export_router)
app.include_router(analytics_router)
app.include_router(po_router)


@app.on_event("startup")
async def startup():
    # Don't crash on a bad DB config: /health then reports the error instead of
    # the service looping on restarts with no response at all.
    try:
        await create_indexes()
    except Exception as e:
        print(f"❌ MongoDB unavailable at startup: {e}")
    print("🚀 InvoiceIQ API started — docs at /docs")


@app.get("/")
async def root():
    return {"app": "InvoiceIQ", "version": "2.1.0", "status": "running", "docs": "/docs"}


@app.get("/health")
async def health():
    try:
        await asyncio.wait_for(get_async_db().command("ping"), timeout=5)
        db = "ok"
    except Exception as e:
        db = f"error: {type(e).__name__}: {str(e)[:200]}"
    return {"status": "ok" if db == "ok" else "degraded", "db": db, "version": "2.1.0"}
