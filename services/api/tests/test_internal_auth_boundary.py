"""The two authentication mechanisms under /internal/*, and the guarantee that neither becomes a blanket exemption.

Decision (architecture, 2026-11): the API has exactly two private surfaces and each keeps its OWN mechanism.
  * /internal/v1/*       BFF -> API, HMAC service signature (SERVICE_AUTH_SECRET) + freshness + single-use nonce.
  * /internal/browser/*  owner diagnostics / read bridge, `Authorization: Bearer <BROWSER_SERVICE_TOKEN>` (>= 32 chars).
Unifying them is a separate task. Until then these tests make sure that
  1. every route under /internal is on exactly one of the two lists below (a new route without a guard fails CI),
  2. a credential for one mechanism never opens the other,
  3. the browser routes keep their current contract (statuses, bodies, allow-listed URL, bounded worker call),
  4. no path trick turns an unauthenticated request into a 200.
"""
import io
import json
import time
from urllib.error import URLError

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import app.service_auth as sa
from app import hq as _hq
from app import main
from app.hq.auth import require_hq_principal
from app.main import app
from app.service_auth import (MemoryNonceStore, require_service_call, require_service_call_audio, require_service_call_media,
                              require_service_call_stream, sign)

SECRET = "unit-test-secret-0123456789abcdef-0123456789abcdef"
BROWSER_TOKEN = "t" * 40
WORKER = "http://safwan-browser.railway.internal:8080"

# The ONLY approved surfaces. Adding a route under /internal requires adding it here deliberately, with its guard.
SIGNED_ROUTES = {
    ("GET", "/internal/v1/ping"),
    # chat -> browser worker bridge (tests/test_browser_tasks.py): signed like /ping, plus its own opt-in flag
    ("POST", "/internal/v1/browser/tasks"),
    ("GET", "/internal/v1/browser/tasks/{task_id}"),
    ("POST", "/internal/v1/browser/tasks/{task_id}/cancel"),
    ("GET", "/internal/v1/browser/tasks/{task_id}/screenshot"),
    # CHAT-BROWSER-2 interactive control (tests/test_browser_interactive.py): same signature, plus the lab-scope opt-in
    ("POST", "/internal/v1/browser/tasks/{task_id}/actions"),
    ("POST", "/internal/v1/browser/tasks/{task_id}/actions/{seq}/approve"),
    ("POST", "/internal/v1/browser/tasks/{task_id}/actions/{seq}/reject"),
    ("POST", "/internal/v1/browser/tasks/{task_id}/finish"),
    # CHAT-AI-1 Claude chat (tests/test_assistant_chat.py): same signature + acting-account allow-list + durable budget
    ("GET", "/internal/v1/assistant/state"),
    ("POST", "/internal/v1/assistant/settings"),
    ("POST", "/internal/v1/assistant/probe"),
    ("GET", "/internal/v1/assistant/conversations"),
    ("GET", "/internal/v1/assistant/conversations/{conversation_id}"),
    ("POST", "/internal/v1/assistant/conversations/{conversation_id}/delete"),
    ("POST", "/internal/v1/assistant/chat"),
    # BASHT Core C2/C4 (tests/test_basht_chat.py): same signature; the engine bridge holds the gateway token, the API its app token
    ("GET", "/internal/v1/basht/sessions"),
    ("POST", "/internal/v1/basht/history"),
    ("POST", "/internal/v1/basht/send"),
    ("GET", "/internal/v1/basht/runs/{run_id}"),
    ("POST", "/internal/v1/basht/runs/{run_id}/stop"),
    # Model control (M): app session only, values validated against the engine's own catalog
    ("GET", "/internal/v1/basht/models"),
    ("GET", "/internal/v1/basht/model"),
    ("POST", "/internal/v1/basht/model"),
    ("POST", "/internal/v1/basht/thinking"),
    ("POST", "/internal/v1/basht/fast"),
    # B3/B4 approvals + live feed (tests/test_basht_live.py): same signature; allow-once/deny only, audited, never automatic
    ("GET", "/internal/v1/basht/approvals"),
    ("POST", "/internal/v1/basht/approvals/history"),
    ("POST", "/internal/v1/basht/approvals/decide"),
    ("POST", "/internal/v1/basht/events"),
    # Voice V2/V3 (tests/test_basht_chat.py): BASHT's own voice and transcription from the engine's config; same signature.
    # /transcribe is the ONE route whose signed body may be 10 MiB of raw audio (require_service_call_audio, see SIGNATURE_GUARDS).
    ("GET", "/internal/v1/basht/voice-status"),  # can BASHT speak now? fixed shape, cached 30 s, never an error (tests/test_basht_voice_status.py)
    ("GET", "/internal/v1/basht/engine-status"),  # version, build, capabilities, limits, link: fixed validated shape, same 30 s engine read (tests/test_basht_engine_status.py)
    ("POST", "/internal/v1/basht/speak"),
    ("POST", "/internal/v1/basht/transcribe"),
    # B1/B2 chat basics + media (tests/test_basht_media.py): same signature. /send-media is the ONE route whose signed JSON may
    # carry up to 19 MiB of photos (require_service_call_media, see SIGNATURE_GUARDS).
    ("POST", "/internal/v1/basht/send-media"),
    ("POST", "/internal/v1/basht/media"),
    ("POST", "/internal/v1/basht/new"),
    ("POST", "/internal/v1/basht/search"),
    # B5–B7 app control (tests/test_basht_control.py): same signature; two audited cron switches, everything else read-only
    ("GET", "/internal/v1/basht/automations"),
    ("GET", "/internal/v1/basht/automations/{job_id}/runs"),
    ("POST", "/internal/v1/basht/automations/{job_id}/run"),
    ("POST", "/internal/v1/basht/automations/{job_id}/enabled"),
    ("GET", "/internal/v1/basht/usage"),
    ("GET", "/internal/v1/basht/memory/status"),
    ("POST", "/internal/v1/basht/memory/search"),
    ("POST", "/internal/v1/basht/memory/item"),
    ("POST", "/internal/v1/basht/memory/file"),
    ("GET", "/internal/v1/basht/capabilities"),
    # B4 independent conversations (tests/test_basht_threads_*.py): same signature, plus an acting account; 404 unless BASHT_THREADS=on.
    # /threads/send and /threads/sends/resend are the two whose signed JSON may carry photos (19 MiB, like /send-media).
    ("POST", "/internal/v1/basht/threads/list"),
    ("POST", "/internal/v1/basht/threads/get"),
    ("POST", "/internal/v1/basht/threads/create"),
    ("POST", "/internal/v1/basht/threads/read"),  # B6-2: the owner has read a conversation (404 unless BASHT_THREADS and BASHT_READ_STATE are on)
    ("POST", "/internal/v1/basht/threads/patch"),
    ("POST", "/internal/v1/basht/threads/send"),
    ("POST", "/internal/v1/basht/threads/sends/status"),
    ("POST", "/internal/v1/basht/threads/sends/resend"),
    ("POST", "/internal/v1/basht/threads/sends/abandon"),
    ("POST", "/internal/v1/basht/threads/sends/pending"),  # review b43 follow-up (a): the unsettled sends of visible conversations
    ("POST", "/internal/v1/basht/threads/run"),
    ("POST", "/internal/v1/basht/threads/stop"),
    ("POST", "/internal/v1/basht/threads/history"),
    ("POST", "/internal/v1/basht/threads/media"),
    ("POST", "/internal/v1/basht/threads/state"),
    ("POST", "/internal/v1/basht/threads/search"),
    ("POST", "/internal/v1/basht/threads/model/get"),
    ("POST", "/internal/v1/basht/threads/model/set"),
    ("POST", "/internal/v1/basht/threads/thinking"),
    ("POST", "/internal/v1/basht/threads/fast"),
    ("POST", "/internal/v1/basht/threads/restore"),
    ("POST", "/internal/v1/basht/threads/legacy/reset"),
    # B7 documents (tests/test_basht_files.py): same signature + an acting account; 404 unless BASHT_FILES (and BASHT_THREADS) are on.
    # The upload is the ONE route whose body is streamed, never buffered (require_service_call_stream: the signed header
    # x-svc-content-sha256 stands for the body, verified by the route as it streams; see SIGNATURE_GUARDS).
    ("POST", "/internal/v1/basht/files"),
    ("POST", "/internal/v1/basht/files/list"),
    ("POST", "/internal/v1/basht/files/delete"),
    ("POST", "/internal/v1/basht/files/cancel"),
    ("GET", "/internal/v1/basht/files/{file_id}"),
    # B8-3 native realtime voice call (tests/test_basht_voice_call.py): same signature; 404 unless BASHT_VOICE_CALL=on; the ephemeral secret
    # is only in the start answer and never logged or audited
    ("POST", "/internal/v1/basht/voice-call/start"),
    ("POST", "/internal/v1/basht/voice-call/tool"),
    ("POST", "/internal/v1/basht/voice-call/end"),
    # A1 one owner session (tests/test_owner_auth.py): same signature; owner code / session secret / passkey proofs in the body
    ("POST", "/internal/v1/auth/config"),
    ("POST", "/internal/v1/auth/login/code"),
    ("POST", "/internal/v1/auth/session"),
    ("POST", "/internal/v1/auth/logout"),
    ("POST", "/internal/v1/auth/logout-all"),
    ("POST", "/internal/v1/auth/sessions/list"),
    ("POST", "/internal/v1/auth/sessions/revoke"),
    ("POST", "/internal/v1/auth/passkeys/list"),
    ("POST", "/internal/v1/auth/passkeys/delete"),
    ("POST", "/internal/v1/auth/passkeys/delete-all"),
    ("POST", "/internal/v1/auth/passkeys/register/options"),
    ("POST", "/internal/v1/auth/passkeys/register/verify"),
    ("POST", "/internal/v1/auth/passkeys/login/options"),
    ("POST", "/internal/v1/auth/passkeys/login/verify"),
}
BROWSER_TOKEN_ROUTES = {("POST", "/internal/browser/smoke"), ("POST", "/internal/browser/read")}
# A THIRD mechanism, present only when HQ_CONTROL_PLANE_ENABLED is set at startup (BASHT HQ control plane, local prototype,
# docs/hq/HQ-CONTROL-PLANE-COORDINATION.md): `require_hq_principal` = the BFF signature above (owner, with a signed account) OR a
# gateway signature (HQ_GATEWAY_TDA_SECRET / HQ_GATEWAY_TDB_SECRET asserting an agentId) OR the broker signature (HQ_BROKER_SECRET,
# limited to app.hq.auth.BROKER_ROUTES). Listed deliberately, route by route.
HQ_ROUTES = {
    ("GET", "/internal/v1/hq/agents"),
    ("POST", "/internal/v1/hq/agents/readiness"),
    ("GET", "/internal/v1/hq/tenants"),
    ("POST", "/internal/v1/hq/tenants"),
    ("POST", "/internal/v1/hq/tenants/access"),
    ("POST", "/internal/v1/hq/tasks"),
    ("POST", "/internal/v1/hq/tasks/get"),
    ("POST", "/internal/v1/hq/tasks/list"),
    ("POST", "/internal/v1/hq/tasks/transition"),
    ("POST", "/internal/v1/hq/grants"),
    ("POST", "/internal/v1/hq/grants/revoke"),
    ("POST", "/internal/v1/hq/grants/check"),
    ("POST", "/internal/v1/hq/approvals/request"),
    ("POST", "/internal/v1/hq/approvals/decide"),
    ("POST", "/internal/v1/hq/approvals/consume"),
    ("POST", "/internal/v1/hq/effects/reserve"),
    ("POST", "/internal/v1/hq/effects/get"),
    ("POST", "/internal/v1/hq/effects/in_flight"),
    ("POST", "/internal/v1/hq/effects/confirm"),
    ("POST", "/internal/v1/hq/effects/unknown"),
    ("POST", "/internal/v1/hq/effects/fail"),
    ("POST", "/internal/v1/hq/effects/reconcile"),
    ("POST", "/internal/v1/hq/effects/retry"),
    ("POST", "/internal/v1/hq/effects/sweep"),
    ("POST", "/internal/v1/hq/budgets"),
    ("POST", "/internal/v1/hq/usage"),
    ("POST", "/internal/v1/hq/budget/check"),
    ("POST", "/internal/v1/hq/kill-switch"),
    ("POST", "/internal/v1/hq/preflight"),
    ("POST", "/internal/v1/hq/oversight/holds"),
    ("POST", "/internal/v1/hq/oversight/holds/list"),
    ("POST", "/internal/v1/hq/oversight/holds/lift"),
    ("POST", "/internal/v1/hq/oversight/holds/sweep"),
    ("POST", "/internal/v1/hq/oversight/alerts"),
    ("POST", "/internal/v1/hq/oversight/alerts/list"),
    ("POST", "/internal/v1/hq/oversight/alerts/ack"),
    ("GET", "/internal/v1/hq/oversight/verify"),
    ("POST", "/internal/v1/hq/audit/list"),
    ("GET", "/internal/v1/hq/audit/verify"),
    ("POST", "/internal/v1/hq/knowledge/propose"),
    ("POST", "/internal/v1/hq/knowledge/approve"),
    ("POST", "/internal/v1/hq/knowledge/search"),
    ("POST", "/internal/v1/hq/sessions/bind"),
    ("POST", "/internal/v1/hq/sessions/binding"),
    ("POST", "/internal/v1/hq/sessions/unbind"),
    ("POST", "/internal/v1/hq/gateway/tool-events"),
    ("POST", "/internal/v1/hq/audit/gateway-events"),
    ("POST", "/internal/v1/hq/broker/events"),
    ("POST", "/internal/v1/hq/audit/heads"),
    # P2 Track C (local prototype, HQ track 0005..0007): business fingerprints, usage meter / budget guard, egress grants,
    # knowledge seed import. Same require_hq_principal; broker-callable ones are in app.hq.auth.BROKER_ROUTES.
    ("POST", "/internal/v1/hq/business/fingerprints/check"),
    ("POST", "/internal/v1/hq/business/fingerprints/reserve"),
    ("POST", "/internal/v1/hq/business/fingerprints/resolve"),
    ("POST", "/internal/v1/hq/business/overrides"),
    ("POST", "/internal/v1/hq/business/fingerprints/list"),
    ("POST", "/internal/v1/hq/usage/model-events"),
    ("POST", "/internal/v1/hq/budget/precheck"),
    ("POST", "/internal/v1/hq/budget/release"),
    ("POST", "/internal/v1/hq/budget/settings"),
    ("POST", "/internal/v1/hq/usage/prices"),
    ("POST", "/internal/v1/hq/usage/prices/list"),
    ("POST", "/internal/v1/hq/usage/summary"),
    ("POST", "/internal/v1/hq/egress/grants/request"),
    ("POST", "/internal/v1/hq/egress/grants/decide"),
    ("POST", "/internal/v1/hq/egress/grants/revoke"),
    ("POST", "/internal/v1/hq/egress/grants/list"),
    ("POST", "/internal/v1/hq/egress/grants/check"),
    ("POST", "/internal/v1/hq/egress/categories"),
    ("POST", "/internal/v1/hq/knowledge/import"),
    ("POST", "/internal/v1/hq/knowledge/leak-markers"),
    # Phase 3: quota sentinel (HQ 0008), persistent search meter (0009; broker principal), organisational operation (0010)
    ("POST", "/internal/v1/hq/quota/signal"),
    ("POST", "/internal/v1/hq/quota/route"),
    ("POST", "/internal/v1/hq/quota/state"),
    ("POST", "/internal/v1/hq/quota/dev-status"),
    ("POST", "/internal/v1/hq/quota/dev-report"),
    ("POST", "/internal/v1/hq/quota/owner-reset"),
    ("POST", "/internal/v1/hq/quota/configure"),
    ("POST", "/internal/v1/hq/egress/search/consume"),
    ("POST", "/internal/v1/hq/org/status"),
    ("POST", "/internal/v1/hq/tasks/delegate"),
    ("POST", "/internal/v1/hq/tasks/dispatch"),
    ("POST", "/internal/v1/hq/tasks/report"),
    ("POST", "/internal/v1/hq/tasks/reports"),
    ("POST", "/internal/v1/hq/visual-assets/propose"),
    ("POST", "/internal/v1/hq/visual-assets/decide"),
    ("POST", "/internal/v1/hq/visual-assets/list"),
    ("POST", "/internal/v1/hq/visual-assets/gate"),
}
HQ_MOUNTED = _hq.enabled()  # evaluated like app/main.py, at import time
# The signature dependency, and its two larger-body variants (same check; 10 MiB raw audio, 19 MiB photo JSON) — each only on
# the routes listed here.
SIGNATURE_GUARDS = {require_service_call, require_service_call_audio, require_service_call_media, require_service_call_stream}
STREAM_BODY_ROUTES = {("POST", "/internal/v1/basht/files")}
AUDIO_BODY_ROUTES = {("POST", "/internal/v1/basht/transcribe")}
MEDIA_BODY_ROUTES = {("POST", "/internal/v1/basht/send-media"), ("POST", "/internal/v1/basht/threads/send"),
                     ("POST", "/internal/v1/basht/threads/sends/resend")}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("SERVICE_AUTH_SECRET", SECRET)
    monkeypatch.setenv("SERVICE_NONCE_STORE", "memory")
    monkeypatch.setenv("BROWSER_SERVICE_TOKEN", BROWSER_TOKEN)
    monkeypatch.setenv("BROWSER_SERVICE_URL", WORKER)
    for var in ("SERVICE_AUTH_SECRET_PREVIOUS", "APP_DATABASE_URL", "DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sa, "_memory_store", MemoryNonceStore())


@pytest.fixture
def worker_calls(monkeypatch):
    """Any attempt to reach the browser worker is recorded; unauthenticated requests must record none."""
    calls: list[str] = []

    def fake(request, timeout):  # noqa: ARG001
        calls.append(request.full_url)
        raise AssertionError("the browser worker must not be contacted")

    monkeypatch.setattr(main.urllib_request, "urlopen", fake)
    return calls


@pytest.fixture
def client():
    return TestClient(app)


def _walk(dependant):
    yield dependant.call
    for sub in dependant.dependencies:
        yield from _walk(sub)


def _flatten(routes, prefix=""):
    """Every concrete route, including those added with include_router (FastAPI keeps those behind a wrapper object).
    Fails closed on anything it does not understand under /internal, so a mounted sub-app cannot hide a route."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, route
        elif hasattr(route, "original_router") and hasattr(route, "include_context"):
            yield from _flatten(route.original_router.routes, prefix + route.include_context.prefix)
        elif type(route).__name__ == "Mount" or getattr(route, "path", "").startswith("/internal"):
            pytest.fail(f"unsupported route object {type(route).__name__} at {getattr(route, 'path', '?')}: cannot prove it is guarded")
        # plain Starlette routes (/docs, /openapi.json, /redoc) are not under /internal


def _internal_routes():
    for path, route in _flatten(app.routes):
        if path == "/internal" or path.startswith("/internal/"):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                yield method, path, route


def _signed_headers(method="GET", target="/internal/v1/ping", body=b""):
    ts, nonce = int(time.time()), f"nonce{time.monotonic_ns():020d}"[-24:]
    return {"x-svc-ts": str(ts), "x-svc-nonce": nonce, "x-svc-sig": sign(SECRET.encode(), method, target, ts, nonce, body)}


# ── 1. inventory: nothing under /internal is unguarded, nothing is silently exempt ───────────────────────────────
def test_every_internal_route_is_on_one_approved_list():
    found = {(m, p) for m, p, _ in _internal_routes()}
    assert found == SIGNED_ROUTES | BROWSER_TOKEN_ROUTES | (HQ_ROUTES if HQ_MOUNTED else set()), (
        "a route under /internal was added or removed: give it an explicit guard and list it in this test deliberately"
    )


def test_every_discovered_internal_route_rejects_an_unauthenticated_call(client, worker_calls):
    """Independent of how a guard is written: whatever lives under /internal must say 401 to a caller with no credentials."""
    routes = list(_internal_routes())
    assert routes, "route discovery returned nothing: the inventory would be vacuous"
    for method, path, _ in routes:
        r = client.request(method, path, json={} if method == "POST" else None)
        assert r.status_code == 401, f"{method} {path} answered {r.status_code} to an unauthenticated request"
    assert worker_calls == []


def test_every_signed_route_depends_on_the_service_signature():
    for method, path, route in _internal_routes():
        if (method, path) in SIGNED_ROUTES:
            deps = set(_walk(route.dependant))
            assert SIGNATURE_GUARDS & deps, f"{method} {path} lost its signature dependency"
            # the larger audio body is allowed on the voice-note route only
            assert (require_service_call_audio in deps) == ((method, path) in AUDIO_BODY_ROUTES), f"{method} {path}: wrong body cap"
            # the larger photo body is allowed on the photo route only
            assert (require_service_call_media in deps) == ((method, path) in MEDIA_BODY_ROUTES), f"{method} {path}: wrong body cap"
            # the streamed (declared-hash) body on the file upload only
            assert (require_service_call_stream in deps) == ((method, path) in STREAM_BODY_ROUTES), f"{method} {path}: wrong body cap"


def test_every_hq_route_depends_on_the_hq_principal_and_nothing_else_does():
    for method, path, route in _internal_routes():
        deps = set(_walk(route.dependant))
        assert (require_hq_principal in deps) == ((method, path) in HQ_ROUTES), f"{method} {path}: wrong mechanism"
    if not HQ_MOUNTED:
        assert not any(p.startswith("/internal/v1/hq") for _, p, _ in _internal_routes()), "HQ routes mounted with the flag off"


def test_there_is_no_global_exemption_or_guard_hiding_behind_middleware():
    # A middleware that special-cased a prefix would be an app-wide exemption. The ONLY one allowed is the reject-only body ceiling
    # (it can answer 413, never let anything through); it authenticates nothing and exempts nothing.
    from app.body_limit import BodyLimitMiddleware

    assert [m.cls for m in app.user_middleware] == [BodyLimitMiddleware]
    assert app.router.dependencies == []


def test_the_two_mechanisms_are_not_mixed_on_one_route():
    for method, path, route in _internal_routes():
        has_signature = bool(SIGNATURE_GUARDS & set(_walk(route.dependant)))
        assert has_signature == ((method, path) in SIGNED_ROUTES), f"{method} {path}: wrong mechanism"


# ── 2. a credential for one mechanism never opens the other ──────────────────────────────────────────────────────
@pytest.mark.parametrize("path", ["/internal/browser/read", "/internal/browser/smoke"])
def test_a_valid_service_signature_does_not_open_the_browser_routes(client, worker_calls, path):
    body = b"{}"
    headers = _signed_headers("POST", path, body) | {"content-type": "application/json"}
    r = client.post(path, content=body, headers=headers)
    assert r.status_code == 401 and r.json() == {"detail": "Unauthorized"}
    assert worker_calls == []


def test_the_browser_token_does_not_open_the_signed_route_and_burns_no_nonce(client):
    r = client.get("/internal/v1/ping", headers={"Authorization": f"Bearer {BROWSER_TOKEN}"})
    assert r.status_code == 401
    # a perfectly valid signed call right afterwards still works: nothing was consumed by the rejected attempt
    assert client.get("/internal/v1/ping", headers=_signed_headers()).status_code == 200


def test_the_service_secret_is_not_accepted_as_a_browser_token(client, worker_calls):
    r = client.post("/internal/browser/read", json={}, headers={"Authorization": f"Bearer {SECRET}"})
    assert r.status_code == 401 and worker_calls == []


# ── 3. browser routes keep their contract and fail closed ────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", ["/internal/browser/read", "/internal/browser/smoke"])
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "bearer " + BROWSER_TOKEN},          # scheme is case-sensitive today: do not loosen it
        {"Authorization": "Basic " + BROWSER_TOKEN},
        {"Authorization": BROWSER_TOKEN},
        {"Authorization": "Bearer " + BROWSER_TOKEN + "x"},
        {"Authorization": "Bearer " + BROWSER_TOKEN[:-1]},
        {"Authorization": "Bearer " + "z" * len(BROWSER_TOKEN)},                         # same length, nothing in common
        {"Authorization": "Bearer " + BROWSER_TOKEN[:-1] + "x"},                        # one character off at the end
        {"Authorization": "Bearer " + "x" + BROWSER_TOKEN[1:]},                         # one character off at the start
        {"Authorization": "Bearer " + BROWSER_TOKEN[:20] + "x" * (len(BROWSER_TOKEN) - 20)},  # long shared prefix
    ],
    ids=["none", "empty", "empty-bearer", "wrong", "lowercase-scheme", "basic", "no-scheme", "longer", "shorter",
         "same-length", "last-char-off", "first-char-off", "shared-prefix"],
)
def test_browser_routes_reject_every_bad_credential_without_touching_the_worker(client, worker_calls, path, headers):
    r = client.post(path, json={}, headers=headers)
    assert r.status_code == 401 and r.json() == {"detail": "Unauthorized"}
    assert worker_calls == []


@pytest.mark.parametrize("path", ["/internal/browser/read", "/internal/browser/smoke"])
@pytest.mark.parametrize("configured", ["", "short", "x" * 31])
def test_browser_routes_are_closed_when_the_token_is_unset_or_weak(client, worker_calls, monkeypatch, path, configured):
    monkeypatch.setenv("BROWSER_SERVICE_TOKEN", configured)
    for presented in (configured, "", "Bearer"):
        headers = {"Authorization": f"Bearer {presented}"}
        assert client.post(path, json={}, headers=headers).status_code == 401
    assert worker_calls == []


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


AUTH = {"Authorization": f"Bearer {BROWSER_TOKEN}"}


def test_smoke_contract_is_unchanged(client, monkeypatch):
    seen = {}

    def fake(request, timeout):
        seen.update(url=request.full_url, auth=request.get_header("Authorization"), body=request.data, timeout=timeout)
        return _Resp(json.dumps({"ok": True, "title": "Example Domain" + "!" * 300}).encode())

    monkeypatch.setattr(main.urllib_request, "urlopen", fake)
    r = client.post("/internal/browser/smoke", json={}, headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "title": ("Example Domain" + "!" * 300)[:200]}
    assert seen["url"] == WORKER + "/v1/navigate" and seen["auth"] == "Bearer " + BROWSER_TOKEN
    assert json.loads(seen["body"]) == {"url": "https://example.com"} and seen["timeout"] == 35


def test_read_contract_is_unchanged(client, monkeypatch):
    seen = {}
    payload = {"ok": True, "title": "T", "url": "https://example.com/", "excerpt": "E" * 5000,
               "screenshot": {"mimeType": "image/jpeg", "base64": "abcd"}, "extra": "dropped"}

    def fake(request, timeout):
        seen.update(timeout=timeout, auth=request.get_header("Authorization"))
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr(main.urllib_request, "urlopen", fake)
    r = client.post("/internal/browser/read", json={"url": "https://example.com/"}, headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "title": "T", "url": "https://example.com/", "excerpt": "E" * 4000,
                        "screenshot": {"mimeType": "image/jpeg", "base64": "abcd"}}
    assert seen["timeout"] == 40 and seen["auth"] == "Bearer " + BROWSER_TOKEN


@pytest.mark.parametrize("path", ["/internal/browser/read", "/internal/browser/smoke"])
def test_worker_failures_become_a_generic_502(client, monkeypatch, path):
    def boom(request, timeout):
        raise URLError("connection refused: http://safwan-browser.railway.internal:8080")

    monkeypatch.setattr(main.urllib_request, "urlopen", boom)
    r = client.post(path, json={}, headers=AUTH)
    assert r.status_code == 502 and "railway.internal" not in r.text and BROWSER_TOKEN not in r.text


def test_read_refuses_oversized_or_non_jpeg_worker_replies(client, monkeypatch):
    huge = json.dumps({"ok": True, "pad": "x" * 400_100}).encode()
    for raw in (huge, json.dumps({"ok": True, "screenshot": {"mimeType": "image/png", "base64": "a"}}).encode(),
                json.dumps({"ok": False, "screenshot": {"mimeType": "image/jpeg", "base64": "a"}}).encode()):
        monkeypatch.setattr(main.urllib_request, "urlopen", lambda request, timeout, raw=raw: _Resp(raw))
        assert client.post("/internal/browser/read", json={}, headers=AUTH).status_code == 502


@pytest.mark.parametrize("url", ["http://example.com", "https://example.com.evil.test", "https://evil.test/https://example.com",
                                 "https://example.com@evil.test", "file:///etc/passwd", "https://169.254.169.254/"])
def test_the_url_allow_list_still_applies_after_authentication(client, worker_calls, url):
    for path in ("/internal/browser/read", "/internal/browser/smoke"):
        assert client.post(path, json={"url": url}, headers=AUTH).status_code == 400
    assert worker_calls == []


def test_the_worker_address_is_pinned(client, worker_calls, monkeypatch):
    monkeypatch.setenv("BROWSER_SERVICE_URL", "http://attacker.example:8080")
    for path in ("/internal/browser/read", "/internal/browser/smoke"):
        assert client.post(path, json={}, headers=AUTH).status_code == 503
    assert worker_calls == []


# ── 4. no path trick turns an unauthenticated request into a success ─────────────────────────────────────────────
@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/internal/browser/read/"), ("POST", "/internal/browser//read"), ("POST", "/internal/browser/READ"),
        ("POST", "/internal/browser/%72ead"), ("POST", "/internal/browser/read;x"), ("POST", "/internal/browser/../browser/read"),
        ("GET", "/internal/v1/ping/"), ("GET", "/internal/v1//ping"), ("GET", "/internal/v1/PING"),
        ("GET", "/internal/v1/%70ing"), ("GET", "/internal/browser/../v1/ping"), ("GET", "/internal/"), ("GET", "/internal"),
        ("GET", "/internal/v1"), ("GET", "/internal/v1/"), ("POST", "/internal/browser"), ("POST", "/internal/browser/"),
        ("GET", "/internal/anything"),
    ],
)
def test_unauthenticated_path_variants_never_succeed(client, worker_calls, path, method):
    body = {"json": {}} if method == "POST" else {}
    first = client.request(method, path, follow_redirects=False, **body)
    assert first.status_code in (307, 308, 401, 404, 405), f"{method} {path} -> {first.status_code}"
    final = client.request(method, path, follow_redirects=True, **body)
    assert final.status_code in (401, 404, 405), f"{method} {path} (redirects followed) -> {final.status_code}"
    assert worker_calls == []


def test_health_is_the_only_unauthenticated_route_outside_internal():
    from app.security import require_auth

    open_routes = {r.path for r in app.routes if isinstance(r, APIRoute) and not r.path.startswith("/internal")
                   and require_auth not in set(_walk(r.dependant))}
    assert open_routes == {"/health"}
