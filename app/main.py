import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.storage import ensure_bucket
from app.routers.admin import router as admin_router
from app.routers.auth import router as auth_router
from app.routers.calculations import router as calculations_router
from app.routers.chat import router as chat_router
from app.routers.clients import router as clients_router
from app.routers.consultants import router as consultants_router
from app.routers.forms import router as forms_router
from app.routers.forms_admin import router as forms_admin_router
from app.routers.free_calculations import router as free_calculations_router
from app.routers.knowledge import router as knowledge_router
from app.routers.meal_plans import router as meal_plans_router
from app.routers.notifications import router as notifications_router
from app.routers.onboarding_tokens import router as onboarding_tokens_router
from app.routers.submissions import router as submissions_router
from app.routers.uploads import router as uploads_router

# Surface application INFO logs (e.g. the meal-planner pipeline) to stdout so
# they appear in `docker compose logs -f backend`. uvicorn only configures its
# own loggers, so the "app" tree needs its own handler.
_log_handler = logging.StreamHandler(sys.stdout)
_log_handler.setFormatter(
    logging.Formatter("%(asctime)s %(levelname)s %(name)s | %(message)s")
)
_app_logger = logging.getLogger("app")
_app_logger.setLevel(logging.INFO)
if not _app_logger.handlers:
    _app_logger.addHandler(_log_handler)
_app_logger.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    ensure_bucket()
    yield


app = FastAPI(title="Kfit Backend", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router, prefix="/auth")
app.include_router(admin_router)
app.include_router(clients_router)
app.include_router(calculations_router)
app.include_router(consultants_router, prefix="/consultants")
app.include_router(free_calculations_router)
app.include_router(knowledge_router)
app.include_router(chat_router)
app.include_router(meal_plans_router)
app.include_router(notifications_router)
app.include_router(uploads_router)
app.include_router(submissions_router)
app.include_router(onboarding_tokens_router)
app.include_router(forms_router)
app.include_router(forms_admin_router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
