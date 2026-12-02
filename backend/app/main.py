from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.agent_control import router as agent_control_router
from app.api.agent_tests import router as agent_tests_router
from app.api.ai import router as ai_router
from app.api.auth import router as auth_router
from app.api.dashboard import router as dashboard_router
from app.api.employee_agent import router as employee_agent_router
from app.api.employees import router as employees_router
from app.api.history import router as history_router
from app.api.licenses import router as licenses_router
from app.api.master_excel import router as master_excel_router
from app.api.upload import router as upload_router
from app.agent.scheduler import start_scheduler, stop_scheduler
from app.database.db import init_db


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    init_db()
    start_scheduler()
    try:
        yield
    finally:
        stop_scheduler()


app = FastAPI(title="LicenseIQ", lifespan=lifespan)
allowed_origins = [
    origin.strip()
    for origin in os.getenv(
        "FRONTEND_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["*"],
)
app.include_router(ai_router)
app.include_router(auth_router)
app.include_router(licenses_router)
app.include_router(employees_router)
app.include_router(master_excel_router)
app.include_router(employee_agent_router)
app.include_router(agent_tests_router)
app.include_router(dashboard_router)
app.include_router(history_router)
app.include_router(agent_control_router)
app.include_router(upload_router)


@app.get("/")
def health_check():
    return {"status": "ok"}
