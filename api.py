"""HTTP-интерфейс Agent+Tools для разбора одной задачи Jira."""

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
from time import monotonic
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from triage import investigate
from triage.draft import MODE_NAMES, save_draft
from triage.fixtures import ISSUE_KEY, FixtureError
from triage.ollama import MODEL, OllamaError, OllamaUnavailable


def service_version() -> str:
    """Вычисляет версию по коду сервиса, агента и списку зависимостей."""
    root = Path(__file__).resolve().parent
    files = [
        root / "api.py",
        root / "requirements.txt",
        *sorted((root / "triage").glob("*.py")),
    ]
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:12]


app = FastAPI(title="Разбор ошибок Sentry", version=service_version())
DRAFT_DIR = Path(os.getenv("TRIAGE_DRAFT_DIR", ".runtime/agent"))
logger = logging.getLogger("uvicorn.error")


class AskRequest(BaseModel, extra="forbid"):
    """Ключ задачи Jira, по которому агент находит события Sentry."""

    issue_key: str = Field(pattern=f"^{ISSUE_KEY.pattern}$", examples=["DEMO-2"])


class AskResponse(BaseModel):
    """Комментарий для дежурного и идентификаторы для поиска запроса в журнале."""

    issue_key: str
    comment: str
    version: str
    request_id: str


class Feedback(BaseModel, extra="forbid"):
    """Отметка дежурного о том, помог ли разбор выбрать следующий шаг."""

    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    helpful: StrictBool


class ApiError(BaseModel):
    """Пояснение к коду ошибки, которое получает клиент."""

    detail: str


@app.middleware("http")
async def log_request(request: Request, call_next):
    """Связывает ответ с записью о времени и статусе без текста задачи и ответа."""
    request.state.request_id = uuid4().hex
    started = monotonic()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = request.state.request_id
        return response
    finally:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "request_id": request.state.request_id,
            "version": app.version,
            "route": getattr(request.scope.get("route"), "path", None),
            "status": status,
            "latency_ms": round((monotonic() - started) * 1000, 1),
        }
        entry.update(getattr(request.state, "details", {}))
        logger.info(json.dumps(entry))


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    """Возвращает пример допустимого запроса без копирования входных данных."""
    if request.url.path == "/feedback":
        return JSONResponse(
            status_code=422,
            content={
                "detail": "Укажите request_id разбора и helpful (true или false)."
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "detail": 'Ожидается JSON с ключом задачи, например {"issue_key":"DEMO-2"}.'
        },
    )


@app.get("/health")
def health() -> dict[str, str]:
    """Проверяет доступность сервиса без вызова модели."""
    return {"status": "ok"}


@app.get("/version")
def version() -> dict[str, str]:
    """Показывает версию сервиса, режим разбора и имя модели."""
    return {"version": app.version, "mode": MODE_NAMES["agent"], "model": MODEL}


@app.post(
    "/ask", responses={code: {"model": ApiError} for code in (422, 500, 502, 503)}
)
def ask(body: AskRequest, request: Request) -> AskResponse:
    """Запускает тот же разбор, что и CLI, и сохраняет черновик по ключу задачи."""
    try:
        result = investigate(body.issue_key)
        metrics = result["metrics"]
        request.state.details = {
            "model_calls": len(result["trace"]),
            "input_tokens": metrics["input_tokens"],
            "output_tokens": metrics["output_tokens"],
            "model_digest": metrics["model_digest"],
        }
        answer = AskResponse(
            issue_key=body.issue_key,
            comment=result["comment"],
            version=app.version,
            request_id=request.state.request_id,
        )
        save_draft(result | answer.model_dump(), DRAFT_DIR)
        return answer
    except FixtureError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OllamaUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except OllamaError as exc:
        raise HTTPException(502, "Не удалось проверить ответ модели.") from exc
    except OSError as exc:
        raise HTTPException(
            500, "Не удалось прочитать задачу или сохранить черновик."
        ) from exc


@app.post("/feedback", status_code=202, responses={422: {"model": ApiError}})
def feedback(body: Feedback, request: Request) -> dict[str, str]:
    """Записывает отметку в журнал для сопоставления с успешным запросом /ask."""
    request.state.details = {"ask_id": body.request_id, "helpful": body.helpful}
    return {"request_id": request.state.request_id}
