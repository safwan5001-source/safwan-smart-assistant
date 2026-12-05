import os
import json
from urllib import request as urllib_request
from urllib.error import HTTPError, URLError
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import browser_token
from .assistant import provider_status
from .audit import audit_log
from .browser_tasks import router as browser_tasks_router
from .body_limit import BodyLimitMiddleware
from .config import SERVICE_VERSION, Settings, get_settings
from .integrations import CATALOG, get_integration, resolve_status
from .internal import router as internal_router
from .basht_chat import router as basht_chat_router
from .basht_live import router as basht_live_router
from .basht_media import router as basht_media_router
from .basht_control import router as basht_control_router
from .basht_threads import router as basht_threads_router
from .basht_files import router as basht_files_router
from .basht_voice_call import router as basht_voice_call_router
from .auth.owner import router as owner_auth_router
from . import hq as _hq
from .hq import ingress as _hq_ingress
from .permissions import PermissionMode, Risk, policy_matrix
from .security import require_auth
from .status import health_payload, integration_summary
from .tools import execute_tool, registry
from .tools.builtin import register_builtin

# W3 (finding 1): decided BEFORE the app exists, so a misconfigured exposure refuses to start (RuntimeError naming the variable).
_INGRESS_MODE = _hq_ingress.startup_mode()
# The interactive docs and the schema are never served in production, whatever the origin of the request (fail closed: anything
# that is not an explicit development/test environment is production, app/config.py).
_DOCS = {} if not get_settings().is_production else {"docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(title="Safwan Assistant API", version=SERVICE_VERSION, **_DOCS)


def _unencodable(v: Any, depth: int = 0) -> bool:
    """A value FastAPI's 422 could not render as UTF-8 (a lone UTF-16 surrogate somewhere in it)."""
    if isinstance(v, str):
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            return True
        return False
    if depth > 8:
        return False
    if isinstance(v, dict):
        return any(_unencodable(x, depth + 1) for x in (*v.keys(), *v.values()))
    if isinstance(v, (list, tuple)):
        return any(_unencodable(x, depth + 1) for x in v)
    return False


@app.exception_handler(RequestValidationError)
async def _validation_error(request, exc):
    """FastAPI's 422 WITHOUT the offending input (B4-sec M-1: a 10 MB photo came back whole in the 422, over the BFF's read cap, so a
    send that was never reserved read as "outcome unknown"; nothing a caller sent is ever echoed back). A lone UTF-16 surrogate in a
    JSON string ("\\ud800") is still the plain 400 bad_request / bad_message it always was."""
    errors = exc.errors()
    if any(_unencodable(e.get("input")) for e in errors):
        return JSONResponse(status_code=400, content={"detail": {"code": "bad_request", "reason": "bad_message"}})
    detail = [{k: v for k, v in e.items() if k not in ("input", "url")} for e in errors]
    try:
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(detail)})
    except UnicodeEncodeError:
        return JSONResponse(status_code=400, content={"detail": {"code": "bad_request", "reason": "bad_message"}})


def _thread_photo_cap() -> int:
    return 19 * 1024 * 1024 if get_settings().basht_threads else 1_048_576


def _file_upload_cap() -> int:
    # B7: the ONE streamed route (POST /internal/v1/basht/files: a raw file of up to 15,000,000 bytes + 64 KiB, = service_auth.
    # MAX_FILE_BODY_BYTES) only while BASHT_FILES (with BASHT_THREADS) is on; off, the generic 1 MiB like every other signed route
    from .service_auth import MAX_FILE_BODY_BYTES
    return MAX_FILE_BODY_BYTES if get_settings().files_on else 1_048_576
register_builtin(registry)
app.include_router(internal_router)
app.include_router(browser_tasks_router)
app.include_router(basht_chat_router)
app.include_router(basht_live_router)
app.include_router(basht_media_router)
app.include_router(basht_control_router)
app.include_router(basht_threads_router)  # B4: 404 for every route unless BASHT_THREADS=on
app.include_router(basht_files_router)  # B7: 404 for every route unless BASHT_FILES=on (and BASHT_THREADS=on)
app.include_router(basht_voice_call_router)  # B8-3: 404 for every route unless BASHT_VOICE_CALL=on
app.include_router(owner_auth_router)
# BASHT HQ control plane (LOCAL PROTOTYPE, docs/hq/HQ-CONTROL-PLANE-COORDINATION.md): mounted only when HQ_CONTROL_PLANE_ENABLED is
# set at startup; with the flag off (the default) the module is not even imported and the route table is exactly as before.
if _hq.enabled():
    from .hq.router import router as hq_router

    app.include_router(hq_router)
# Ceilings applied BEFORE any body is buffered (independent review IR-A1). The browser routes take a ~100-byte JSON; the signed
# prefix matches service_auth.MAX_BODY_BYTES. This layer only rejects; each route keeps its own authentication.
# Two signed routes take more, each matching its own service_auth variant: the voice-note route (raw audio,
# MAX_AUDIO_BODY_BYTES = 10 MiB) and the photo route (base64 images in JSON, MAX_MEDIA_BODY_BYTES = 19 MiB).
# The longest matching prefix wins (body_limit.py), so both route entries override the generic "/internal/" ceiling.
app.add_middleware(BodyLimitMiddleware, limits=[("/internal/browser/", 4096), ("/internal/v1/browser/", 4096),
                                                ("/internal/v1/basht/transcribe", 10 * 1024 * 1024),
                                                ("/internal/v1/basht/send-media", 19 * 1024 * 1024),
                                                # B4: the two thread routes that carry photos (base64 JSON, same cap as send-media)
                                                # ONLY while BASHT_THREADS=on (review M-6: flag off = the generic 1 MiB, as before);
                                                # every other /threads/sends/* route keeps the generic 1 MiB
                                                ("/internal/v1/basht/threads/send", _thread_photo_cap),
                                                ("/internal/v1/basht/threads/sends/", 1_048_576),
                                                ("/internal/v1/basht/threads/sends/resend", _thread_photo_cap),
                                                # B7: the file upload (exactly ".../files"); its sub-routes (list, delete, download) 1 MiB
                                                ("/internal/v1/basht/files", _file_upload_cap),
                                                ("/internal/v1/basht/files/", 1_048_576),
                                                ("/internal/", 1_048_576)])
# W3 (review finding 4): with the control plane on, /internal/v1/hq/* without well-formed, fresh signature headers is a uniform 401
# before any body is read or parsed, and framework 400/404/405/422 answers before a verified signature are the same 401.
if _hq.enabled():
    app.add_middleware(_hq_ingress.HQPreAuthMiddleware)
# W3: HQ_PUBLIC_INGRESS=hq-only (app/hq/ingress.py) lets a request from OUTSIDE the private network reach only /internal/v1/hq/* and
# /health, so a public domain can carry the signed HQ calls of the gateway and broker (another Railway project) without exposing the
# rest of the API. Added last = outermost: it decides before the body limit, any route or any database work. Not installed when
# unset/off/`unguarded`; startup_mode() above refuses those whenever the service has a public domain (or HQ is on without the opt-out).
if _INGRESS_MODE:
    app.add_middleware(_hq_ingress.HQPublicIngressMiddleware)


class TaskRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=4000)
    permission_mode: PermissionMode


class TaskReceipt(BaseModel):
    task_id: str
    status: str
    permission_mode: PermissionMode
    message: str


class ToolExecuteRequest(BaseModel):
    tool: str = Field(min_length=1, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict, max_length=20)
    permission_mode: PermissionMode


class BrowserSmokeRequest(BaseModel):
    url: str = Field(default="https://example.com", max_length=200)


@app.post("/internal/browser/smoke")
def browser_smoke(payload: BrowserSmokeRequest, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Owner-controlled diagnostic. Does not change normal production authentication."""
    expected = os.environ.get("BROWSER_SERVICE_TOKEN", "")
    if not browser_token.authorized(authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if payload.url != "https://example.com":
        raise HTTPException(status_code=400, detail="Only example.com may be tested")
    host = os.environ.get("BROWSER_SERVICE_URL", "").rstrip("/")
    if host != "http://safwan-browser.railway.internal:8080":
        raise HTTPException(status_code=503, detail="Browser worker is not configured")
    body = json.dumps({"url": payload.url}).encode("utf-8")
    req = urllib_request.Request(host + "/v1/navigate", body, {
        "Authorization": "Bearer " + expected, "Content-Type": "application/json"
    }, method="POST")
    try:
        with urllib_request.urlopen(req, timeout=35) as response:
            data = json.load(response)
    except (HTTPError, URLError, TimeoutError, ValueError):
        raise HTTPException(status_code=502, detail="Browser worker request failed") from None
    return {"ok": data.get("ok") is True, "title": str(data.get("title", ""))[:200]}


@app.post("/internal/browser/read")
def browser_read(payload: BrowserSmokeRequest, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Private read-only proof of concept. Never expose its service token to browsers."""
    expected = os.environ.get("BROWSER_SERVICE_TOKEN", "")
    if not browser_token.authorized(authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if payload.url not in ("https://example.com", "https://example.com/"):
        raise HTTPException(status_code=400, detail="Only example.com may be tested")
    host = os.environ.get("BROWSER_SERVICE_URL", "").rstrip("/")
    if host != "http://safwan-browser.railway.internal:8080":
        raise HTTPException(status_code=503, detail="Browser worker is not configured")
    req = urllib_request.Request(
        host + "/v1/navigate",
        json.dumps({"url": payload.url}).encode("utf-8"),
        {"Authorization": "Bearer " + expected, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib_request.urlopen(req, timeout=40) as response:
            raw = response.read(400_001)
            if len(raw) > 400_000:
                raise ValueError("Oversized browser response")
            data = json.loads(raw)
        shot = data.get("screenshot")
        if not isinstance(shot, dict) or shot.get("mimeType") != "image/jpeg":
            raise ValueError("Missing JPEG")
        base64_value = shot.get("base64")
        if not isinstance(base64_value, str) or len(base64_value) > 335_000:
            raise ValueError("Invalid JPEG payload")
        if data.get("ok") is not True:
            raise ValueError("Browse failed")
        return {
            "ok": True,
            "title": str(data.get("title", ""))[:200],
            "url": str(data.get("url", ""))[:500],
            "excerpt": str(data.get("excerpt", ""))[:4000],
            "screenshot": {"mimeType": "image/jpeg", "base64": base64_value},
        }
    except (HTTPError, URLError, TimeoutError, ValueError, TypeError):
        raise HTTPException(status_code=502, detail="Browser read failed") from None


@app.get("/health")
def health(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """Public, minimal and truthful: what is actually running right now."""
    return health_payload(settings)


@app.head("/health", include_in_schema=False)
def health_head(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """HEAD /health (uptime checkers probe with it; the W3 ingress guard allows GET|HEAD). Same answer, the server drops the body."""
    return health_payload(settings)


@app.get("/capabilities")
def capabilities(settings: Settings = Depends(get_settings), _: str = Depends(require_auth)) -> dict[str, Any]:
    tools = registry.all()
    return {
        "environment": settings.env,
        "auth_mode": settings.auth_mode,
        "assistant": provider_status(settings),
        "tools": {"total": len(tools), "implemented": sum(t.implemented for t in tools)},
        "integrations": integration_summary(),
        "task_execution": False,
    }


@app.get("/permissions/policy")
def permissions_policy(_: str = Depends(require_auth)) -> dict[str, Any]:
    return {"modes": [m.value for m in PermissionMode], "risks": [r.value for r in Risk], "matrix": policy_matrix()}


@app.get("/tools")
def list_tools(_: str = Depends(require_auth)) -> dict[str, Any]:
    return {"tools": [t.public() for t in registry.all()]}


@app.post("/tools/execute")
def run_tool(request: ToolExecuteRequest, actor: str = Depends(require_auth)) -> dict[str, Any]:
    result = execute_tool(registry, request.tool, request.arguments, request.permission_mode, actor=actor)
    if result.status == "unknown_tool":
        raise HTTPException(status_code=404, detail={"code": "unknown_tool", "message": "Unknown tool."})
    return result.public()


@app.get("/integrations")
def list_integrations(_: str = Depends(require_auth)) -> dict[str, Any]:
    return {"integrations": [spec.public(os.environ) for spec in CATALOG]}


@app.get("/integrations/{integration_id}")
def get_one_integration(integration_id: str, _: str = Depends(require_auth)) -> dict[str, Any]:
    spec = get_integration(integration_id)
    if spec is None:
        raise HTTPException(status_code=404, detail={"code": "unknown_integration", "message": "Unknown integration."})
    return spec.public(os.environ)


@app.get("/audit")
def get_audit(limit: int = Query(50, ge=1, le=200), _: str = Depends(require_auth)) -> dict[str, Any]:
    return {"entries": audit_log.recent(limit)}


@app.post("/tasks", response_model=TaskReceipt, status_code=202)
def create_task(request: TaskRequest, actor: str = Depends(require_auth)) -> TaskReceipt:
    # Deliberately does not persist, dispatch or execute anything yet.
    audit_log.record("task.receive", actor=actor, mode=request.permission_mode.value, status="not_scheduled")
    return TaskReceipt(task_id=str(uuid4()), status="not_scheduled", permission_mode=request.permission_mode,
                       message="Foundation only: task was not saved or executed.")
