"""
BackNine Health API — FastAPI backend
Routes:
  GET  /health
  GET  /auth/oura                    → redirect to Oura OAuth
  GET  /auth/oura/callback           → exchange code, store tokens
  POST /auth/logout
  GET  /api/dashboard                → full dashboard payload
  GET  /api/wearables                → list connected wearables
  DELETE /api/wearables/{provider}   → disconnect a wearable
"""
import asyncio
import io, logging, os, secrets
import sbpool  # noqa: F401  — one Supabase client per process (2026-11-03); must precede every other local import
import ai_usage  # noqa: F401  — counts every Anthropic call by surface (2026-12-02)
from datetime import datetime, timedelta, timezone, date

log = logging.getLogger(__name__)
from typing import Optional, Tuple

from fastapi import FastAPI, HTTPException, Depends, Request, Response, UploadFile, File, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, JSONResponse, PlainTextResponse
from dotenv import load_dotenv
from jose import jwt, jwk, JWTError
import httpx
import time as _time

from oura import build_auth_url, exchange_code, refresh_token as oura_refresh, fetch_all, fetch_workouts as oura_fetch_workouts, fetch_sessions as oura_fetch_sessions, fetch_enhanced_tags as oura_fetch_tags, fetch_naps as oura_fetch_naps, parse_oura_data, parse_oura_vo2_max, fetch_personal_info
from coaching import generate_coaching, coach_overall, coach_sleep, coach_activity
from models import DashboardResponse, DailyMetrics, WearableConnection
import nutrition as nutr
import bp
import doctor_report as dr
import cardiometabolic_report as cardio_rep
import pre_procedure_report as preproc_rep
import training_recovery_report as train_rep
import nutrition_body_comp_report as nutri_rep
import goal_progress_report as goalprog_rep
import annual_physical_report as annual_rep
import report_narrative as narrate_mod
import system_templates as sys_tmpl
import daily_insight as di
import symptoms as sym
import stack as stk
import today_workout as tw
import training as trn
import exercise_progression as exprog
import training_load as tload
import nutrition_today_extras as nut_extras
import tonight_sleep as ts
import weekly_recap as wrecap
import oura_tags as otags
import journal as jrnl
import coach_memory as cmem
import data_freshness as freshness
import onboarding as onb
import doctor_one_pager as dop
import friends_glance as fr_glance
import coach_al_group_voice as cag
import labs as lbs
import labs_ocr as lbs_ocr
import challenges as chl
import apple_health as ah
import oura_cache as oc
import insights as ins
import progress as prog
import predictions as prd
import longevity as lon
import longevity_history as lonh
import biological_age as bioage
import healthspan as hspan
import chat as ch
import briefing as brf
import weekly_insight as wins
import friends as frd
import leagues as lg
import groups as grp
import goals as gl
import gear_reviews as gr
import gear_ai as gai
import gear_demand as gd
import nutrition_ai as nai
import training_ai as tai
import observations as obs

load_dotenv()

# ── config ────────────────────────────────────────────────────────────────────
OURA_CLIENT_ID      = os.getenv("OURA_CLIENT_ID", "")
OURA_CLIENT_SECRET  = os.getenv("OURA_CLIENT_SECRET", "")
OURA_REDIRECT_URI   = os.getenv("OURA_REDIRECT_URI", "http://localhost:8000/auth/oura/callback")
FRONTEND_URL        = os.getenv("FRONTEND_URL", "http://localhost:3000")
BACKEND_URL         = os.getenv("BACKEND_URL", "https://backnine-api.onrender.com")
SUPABASE_URL        = os.getenv("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
ENVIRONMENT         = os.getenv("ENVIRONMENT", "development")
# Random token you generate once and set in Render env vars.
# Oura uses it to verify your webhook endpoint during subscription setup.
OURA_WEBHOOK_TOKEN  = os.getenv("OURA_WEBHOOK_TOKEN", "")
# Supabase JWT secret — from Supabase dashboard → Settings → API → JWT Secret
SUPABASE_JWT_SECRET = os.getenv("SUPABASE_JWT_SECRET", "")
# Protect the /admin/* routes — set any strong secret in Render env vars.
ADMIN_KEY           = os.getenv("ADMIN_KEY", "")

# ── Supabase client (lazy — only used when env vars present) ──────────────────
_supabase = None

def get_supabase():
    global _supabase
    if _supabase is None and SUPABASE_URL and SUPABASE_SERVICE_KEY:
        from supabase import create_client
        _supabase = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
    return _supabase


def _age_from_birthdate(birthdate) -> Optional[int]:
    """Compute current age (years) from an ISO birthdate string/date."""
    try:
        from datetime import date as _date
        b = _date.fromisoformat(str(birthdate)[:10])
        t = _date.today()
        age = t.year - b.year - ((t.month, t.day) < (b.month, b.day))
        return age if 0 <= age <= 130 else None
    except Exception:
        return None


def _get_profile(user_id: str) -> dict:
    """Return the user's profile row, or {} if not found.

    If a birthdate is set, age is derived from it (always current) and written
    onto the profile's `age` field — so every consumer (longevity score, chat,
    briefing) keeps reading `age` but never sees a stale number. Falls back to
    the stored `age` for users who haven't entered a birthday.
    """
    try:
        db = get_supabase()
        if not db:
            return {}
        res = db.table("user_profiles").select("*").eq("user_id", user_id).execute()
        prof = res.data[0] if res.data else {}
        bd = prof.get("birthdate")
        if bd:
            derived = _age_from_birthdate(bd)
            if derived is not None:
                prof["age"] = derived
        return prof
    except Exception:
        return {}


# ── Daily streak (derived from daily_briefings) ───────────────────────────────
#
# A row in daily_briefings exists for every day the user has opened BackNine
# (the briefing endpoint writes one on first dashboard load each day). Counting
# consecutive dates from today backwards gives us the user's app-open streak
# for free — no new table required.

def _compute_app_streak(user_id: str, today_str: str) -> int:
    """Return the user's consecutive-days-opened streak ending today.

    A day is 'opened' if there's a daily_briefings row for that date. We walk
    backwards from `today_str` until we hit the first gap; that gap's count
    is the streak. If the user hasn't opened today yet (no briefing row),
    the streak still includes yesterday and back, since today is in progress.
    """
    db = get_supabase()
    if not db:
        return 0
    try:
        # Fetch dates from the last ~100 days (more than enough to bound
        # any sane streak, while capping the read).
        cutoff = (datetime.strptime(today_str, "%Y-%m-%d") - timedelta(days=100)).strftime("%Y-%m-%d")
        res = (
            db.table("daily_briefings")
            .select("date")
            .eq("user_id", user_id)
            .gte("date", cutoff)
            .order("date", desc=True)
            .execute()
        )
    except Exception:
        return 0
    dates = {str(r["date"]) for r in (res.data or [])}
    if not dates:
        return 0
    streak = 0
    # Walk from today backwards. If today isn't in the set, start from yesterday
    # so an in-progress day doesn't reset the streak.
    cursor = datetime.strptime(today_str, "%Y-%m-%d").date()
    if cursor.isoformat() not in dates:
        cursor -= timedelta(days=1)
    while cursor.isoformat() in dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


# ── Daily check-in (mood / energy) ────────────────────────────────────────────

ALLOWED_MOODS = {"great", "good", "okay", "tired", "off"}


def _get_checkin(user_id: str, date_str: str) -> Optional[dict]:
    """Return the user's check-in for a specific date, or None."""
    db = get_supabase()
    if not db:
        return None
    try:
        res = (
            db.table("daily_checkins")
            .select("mood, created_at, date")
            .eq("user_id", user_id)
            .eq("date", date_str)
            .limit(1)
            .execute()
        )
        return (res.data or [None])[0]
    except Exception:
        return None


# NOTE: The @app.get / @app.post route registrations for /api/checkin/today
# and /api/checkin live further down in this file (after `app = FastAPI(...)`
# is created). Don't move them back up here — decorators run at import time,
# and using `app` before it's defined will NameError and prevent the backend
# from booting on Render.


def _resolve_oura_anchor(user_id: str, rm: dict, slm: dict, am: dict, smm: dict) -> tuple[str, dict, dict, dict, dict]:
    """Resolve a timezone-safe Oura anchor and pull today's row from each stream.

    Returns (anchor, t_rdy, t_sl, t_act, t_sm). Mirrors the dashboard endpoint's
    canonical anchor logic — fixes the chat + briefing endpoints which were
    naively using datetime.now() (server UTC, off by a day after 8 PM ET) and
    pulling smm at the wrong key. See CONTEXT.md "Timezone-safe today".

    The sleep model row (t_sm) falls back through:
      1. smm[anchor]                — direct hit
      2. smm[anchor - 1 day]        — bedtime-date keying (Oura quirk)
      3. Apple Health for that date — Oura session not yet synced
    """
    today_str = datetime.now().strftime("%Y-%m-%d")
    all_oura_dates = sorted(set(list(rm) + list(slm) + list(am)))
    oura_today = all_oura_dates[-1] if all_oura_dates else today_str
    oura_yesterday = (
        datetime.strptime(oura_today, "%Y-%m-%d") - timedelta(days=1)
    ).strftime("%Y-%m-%d")

    def _scored(d: str, mapping: dict) -> bool:
        s = mapping.get(d, {}).get("score")
        return bool(s and s > 0)

    if _scored(oura_today, slm):
        anchor = oura_today
    elif _scored(oura_yesterday, slm):
        anchor = oura_yesterday
    elif slm:
        scored = [d for d in sorted(slm, reverse=True) if slm[d].get("score")]
        anchor = scored[0] if scored else sorted(slm)[-1]
    else:
        anchor = oura_today

    t_rdy = rm.get(anchor, {})
    t_sl  = slm.get(anchor, {})
    t_act = am.get(anchor, {})

    # smm lookup — direct anchor first, Apple Health as fallback. We deliberately
    # do NOT fall back to smm[anchor - 1 day]: Oura's /sleep endpoint keys
    # sessions by wake date in its `day` field (verified empirically), so a
    # missing smm[anchor] means Oura's session detail for last night hasn't
    # synced yet — not that the data is offset to the prior day. Reading
    # anchor-1 would surface a session from two nights ago and let Coach Al
    # confidently report stale numbers. Better to leave sleep empty so the
    # prompt honestly omits it.
    t_sm = smm.get(anchor, {}) or {}
    if not t_sm.get("total"):
        try:
            ah_day = ah.get_day(user_id, anchor)
            if ah_day and (ah_day.get("sleep_hours") or ah_day.get("hrv")):
                sh  = ah_day.get("sleep_hours") or 0
                if sh > 12:
                    sh = 0  # impossible night = overlap artifact; say nothing rather than narrate it
                sdh = ah_day.get("sleep_deep_hours") or 0
                srh = ah_day.get("sleep_rem_hours") or 0
                t_sm = {
                    "total":      int(sh  * 3600) if sh  else None,
                    "deep":       int(sdh * 3600) if sdh else None,
                    "rem":        int(srh * 3600) if srh else None,
                    "hrv":        ah_day.get("hrv"),
                    "rhr":        ah_day.get("resting_hr"),
                    "_source":    "apple_health",
                }
        except Exception:
            pass

    return anchor, t_rdy, t_sl, t_act, t_sm


# ── app ───────────────────────────────────────────────────────────────────────
app = FastAPI(
    title="BackNine Health API",
    version="0.1.0",
    docs_url="/docs" if ENVIRONMENT != "production" else None,
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        FRONTEND_URL,
        "http://localhost:3000",
        "https://back-nine-six.vercel.app",
        "https://back-nine-d28t.vercel.app",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Server-Timing", "X-BackNine-Ms"],
)


@app.middleware("http")
async def _server_timing(request: Request, call_next):
    """Server time on every API response (2026-11-03, "speed could be a
    killer"): `Server-Timing: app;dur=…` shows in any browser's Network
    tab, and slow requests (>2 s) are logged with their path so Render
    logs answer "what was slow" without guessing."""
    import time as _t
    t0 = _t.perf_counter()
    _acct = sbpool.begin_request()
    response = await call_next(request)
    ms = (_t.perf_counter() - t0) * 1000
    try:
        response.headers["Server-Timing"] = f'app;dur={ms:.0f}, db;dur={_acct["ms"]:.0f};desc="{_acct["n"]} calls"'
        response.headers["X-BackNine-Ms"] = f"{ms:.0f}"
        response.headers["Timing-Allow-Origin"] = "*"   # lets the browser expose Server-Timing cross-origin
    except Exception:
        pass
    if ms > 2000 and request.url.path.startswith("/api/"):
        try:
            import readcache as _rc
            log.warning("slow request: %s %s %.0f ms (db %d calls %.0f ms; readcache %s)", request.method, request.url.path, ms, _acct["n"], _acct["ms"], _rc.stats())
        except Exception:
            log.warning("slow request: %s %s %.0f ms", request.method, request.url.path, ms)
    return response

@app.exception_handler(Exception)
async def debug_exception_handler(request: Request, exc: Exception):
    """Return 500s with CORS headers so browsers actually expose the
    error to JavaScript. Starlette's CORSMiddleware doesn't add headers
    to responses returned by exception handlers, so we do it manually
    here — otherwise Safari shows every 500 as an opaque 'Load failed'
    and there's no way to debug from the browser side."""
    import traceback
    origin = request.headers.get("origin", "")
    _ALLOWED_ORIGINS = {
        FRONTEND_URL,
        "http://localhost:3000",
        "https://back-nine-six.vercel.app",
        "https://back-nine-d28t.vercel.app",
    }
    headers: dict[str, str] = {}
    if origin in _ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"]      = origin
        headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"]                             = "Origin"
    return JSONResponse(
        status_code=500,
        content={"error": str(exc), "trace": traceback.format_exc()},
        headers=headers,
    )

@app.get("/debug-sb")
def debug_supabase():
    """Temporary: test Supabase connection and return diagnostic info."""
    url = os.getenv("SUPABASE_URL", "")
    key = os.getenv("SUPABASE_SERVICE_KEY", "")
    return {
        "url_set":      bool(url),
        "url_prefix":   url[:30] if url else None,
        "key_set":      bool(key),
        "key_prefix":   key[:20] if key else None,
        "key_suffix":   key[-10:] if key else None,
        "key_length":   len(key) if key else 0,
    }


@app.get("/debug-env")
def debug_env():
    """Which URLs is the backend actually configured to redirect to?
    Used to diagnose the "keep getting logged out" bug — the OAuth
    callback bounces users to FRONTEND_URL, so if that's stale, tokens
    end up in localStorage on the wrong domain."""
    return {
        "FRONTEND_URL":       os.getenv("FRONTEND_URL", "(unset)"),
        "OURA_REDIRECT_URI":  os.getenv("OURA_REDIRECT_URI", "(unset)"),
        "expected_frontend":  "https://www.backnine.health",
        "expected_oura_uri":  "https://backnine-hu60.onrender.com/auth/oura/callback",
    }

# ── JWT session helpers ───────────────────────────────────────────────────────
# Sessions are encoded as signed JWTs stored in an HttpOnly cookie.
# No server-side store — survives backend restarts automatically.
JWT_SECRET = os.getenv("JWT_SECRET", "dev-change-me-in-production")
JWT_ALGO   = "HS256"


def _encode_session(session: dict) -> str:
    return jwt.encode(session, JWT_SECRET, algorithm=JWT_ALGO)


def _decode_session(token: str) -> Optional[dict]:
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except JWTError:
        return None


# ── Supabase JWT verification ─────────────────────────────────────────────────
# Supabase now signs user JWTs with asymmetric keys (ES256 / ECC P-256) via a
# rotating "JWT Signing Keys" model, published at /auth/v1/.well-known/jwks.json.
# Older projects used a single HS256 secret (SUPABASE_JWT_SECRET) — we still
# fall back to that for back-compat in case a project is on the legacy model.

_jwks_cache: dict = {"keys": None, "fetched_at": 0.0}
_JWKS_TTL_SECONDS = 60 * 60   # refetch hourly; ample for key rotations


def _get_supabase_jwks() -> Optional[list]:
    """Fetch + cache Supabase's JWKS document. Returns the list of JWK dicts."""
    now = _time.time()
    cached = _jwks_cache["keys"]
    if cached and (now - _jwks_cache["fetched_at"]) < _JWKS_TTL_SECONDS:
        return cached
    base = SUPABASE_URL.rstrip("/") if SUPABASE_URL else ""
    if not base:
        return None
    try:
        resp = httpx.get(f"{base}/auth/v1/.well-known/jwks.json", timeout=5.0)
        resp.raise_for_status()
        keys = (resp.json() or {}).get("keys", [])
        _jwks_cache["keys"] = keys
        _jwks_cache["fetched_at"] = now
        return keys
    except Exception:
        # Don't kill the request on a JWKS hiccup — caller will fall through to
        # the HS256 path or return 401. Keep any stale cache.
        return cached


def _verify_supabase_jwt(token: str) -> Optional[dict]:
    """
    Verify a JWT issued by Supabase Auth.
    Returns the claims dict (including sub = user UUID) or None if invalid.

    Tries asymmetric (JWKS, ES256/RS256) first since that's the current Supabase
    default; falls back to legacy HS256 for back-compat with older projects.
    Logs each step to stdout so failures are visible in Render logs.
    """
    log_prefix = "[supa-jwt]"

    # 1. Asymmetric path — read the kid from the header, look it up in JWKS.
    try:
        header = jwt.get_unverified_header(token)
        kid    = header.get("kid")
        alg    = header.get("alg") or "ES256"
        print(f"{log_prefix} header alg={alg} kid={kid}", flush=True)

        if kid and alg != "HS256":
            jwks = _get_supabase_jwks()
            if not jwks:
                print(f"{log_prefix} JWKS fetch returned empty (SUPABASE_URL set? net ok?)", flush=True)
            else:
                print(f"{log_prefix} JWKS has {len(jwks)} key(s)", flush=True)
                key_dict = next((k for k in jwks if k.get("kid") == kid), None)
                if not key_dict:
                    print(f"{log_prefix} no JWK matches kid={kid}; available={[k.get('kid') for k in jwks]}", flush=True)
                else:
                    # Approach A: jose's jwk.construct + jwt.decode
                    try:
                        public_key = jwk.construct(key_dict, algorithm=alg)
                        claims = jwt.decode(
                            token, public_key,
                            algorithms=[alg],
                            audience="authenticated",
                        )
                        print(f"{log_prefix} verified via jose.jwk.construct sub={claims.get('sub')}", flush=True)
                        return claims
                    except Exception as e:
                        print(f"{log_prefix} jose.jwk.construct path failed: {type(e).__name__}: {e}", flush=True)

                    # Approach B: pass JWK dict directly to jwt.decode (older jose API)
                    try:
                        claims = jwt.decode(
                            token, key_dict,
                            algorithms=[alg],
                            audience="authenticated",
                        )
                        print(f"{log_prefix} verified via dict-direct sub={claims.get('sub')}", flush=True)
                        return claims
                    except Exception as e:
                        print(f"{log_prefix} dict-direct path failed: {type(e).__name__}: {e}", flush=True)

                    # Approach C: build EC public key with cryptography, verify with PyJWT-style flow
                    try:
                        from cryptography.hazmat.primitives.asymmetric import ec
                        from jose.utils import base64url_decode
                        x = int.from_bytes(base64url_decode(key_dict["x"].encode()), "big")
                        y = int.from_bytes(base64url_decode(key_dict["y"].encode()), "big")
                        pub_numbers = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1())
                        public_key  = pub_numbers.public_key()
                        claims = jwt.decode(
                            token, public_key,
                            algorithms=[alg],
                            audience="authenticated",
                        )
                        print(f"{log_prefix} verified via cryptography-direct sub={claims.get('sub')}", flush=True)
                        return claims
                    except Exception as e:
                        print(f"{log_prefix} cryptography-direct path failed: {type(e).__name__}: {e}", flush=True)
    except Exception as e:
        print(f"{log_prefix} header parse / outer failure: {type(e).__name__}: {e}", flush=True)

    # 2. Legacy HS256 path — used by older Supabase projects.
    if SUPABASE_JWT_SECRET:
        try:
            claims = jwt.decode(
                token,
                SUPABASE_JWT_SECRET,
                algorithms=["HS256"],
                audience="authenticated",
            )
            print(f"{log_prefix} verified via legacy HS256 sub={claims.get('sub')}", flush=True)
            return claims
        except JWTError as e:
            print(f"{log_prefix} legacy HS256 path failed: {e}", flush=True)
            return None

    print(f"{log_prefix} all verification paths exhausted → returning None", flush=True)
    return None


# Transient OAuth state nonces (in-memory is fine — just a replay guard)
_oauth_states: dict = {}  # state → timestamp


# ── helpers ───────────────────────────────────────────────────────────────────

def _session_cookie_name() -> str:
    return "bn_session"


def _get_session(request: Request) -> Optional[dict]:
    # Check cookie first
    token = request.cookies.get(_session_cookie_name())
    if token:
        return _decode_session(token)
    # Fall back to Authorization header (cross-origin: Vercel → Render)
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return _decode_session(auth[7:])
    return None


def _set_session_cookie(response, session: dict) -> None:
    """Write the session dict as a signed JWT into the HttpOnly cookie."""
    token = _encode_session(session)
    response.set_cookie(
        key=_session_cookie_name(),
        value=token,
        httponly=True,
        secure=True,
        samesite="none",
        max_age=60 * 60 * 24 * 30,  # 30 days
    )


def _require_session(request: Request) -> dict:
    # 1. Cookie-based session (existing Oura OAuth flow)
    token = request.cookies.get(_session_cookie_name())
    if token:
        decoded = _decode_session(token)
        if decoded and decoded.get("user_id"):
            return decoded

    # 2. Authorization: Bearer header
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        bearer = auth[7:]
        # Try our own JWT first (existing Oura sessions sent as Bearer)
        decoded = _decode_session(bearer)
        if decoded and decoded.get("user_id"):
            return decoded
        # Try Supabase JWT (email/Google sign-in)
        claims = _verify_supabase_jwt(bearer)
        if claims and claims.get("sub"):
            return {
                "user_id":  claims["sub"],   # Supabase UUID
                "provider": "supabase",
                "email":    claims.get("email"),
                "access_token": None,        # no Oura token yet
            }

    raise HTTPException(status_code=401, detail="Not authenticated")


async def _ensure_valid_token(session: dict) -> Tuple[Optional[str], Optional[dict]]:
    """Return (access_token, updated_session_or_None).
    updated_session is set when tokens were refreshed so the caller can
    write a fresh JWT cookie back to the client.

    Returns (None, None) when the session has no Oura connection at all
    (Supabase-Auth-only users, or users who never linked their ring).
    Callers must gracefully handle the None token — this used to raise
    KeyError which crashed /api/nutrition/summary and any other endpoint
    that unconditionally called this helper.
    """
    if not session.get("access_token"):
        # No Oura link on this session — return cleanly, don't blow up.
        return None, None

    # ── Multi-device token war fix (David 2026-09-20) ────────────────
    # Oura refresh tokens are SINGLE-USE. Each device's session JWT
    # carries its own copy of the tokens, so whenever the iOS app
    # refreshed, the website's embedded refresh token was silently
    # invalidated — and the next website visit demanded "reconnect
    # Oura" (and vice versa, forever). The DB is now the source of
    # truth: before refreshing, adopt newer tokens from the central
    # store; on invalid_grant, retry once with the central refresh
    # token; after any successful refresh, persist to BOTH token
    # tables (the old code wrote only wearable_connections, whose
    # UUID user_id column can't even hold text ids like David's —
    # so his refreshes were never persisted at all).
    user_id = session.get("user_id")
    db = get_supabase()

    def _central_tokens() -> Optional[dict]:
        if not (db and user_id):
            return None
        for table in ("wearable_connections", "oura_connections"):
            try:
                q = db.table(table).select("access_token, refresh_token, expires_at")
                q = q.eq("user_id", user_id)
                if table == "wearable_connections":
                    q = q.eq("provider", "oura")
                rows = (q.limit(1).execute()).data or []
                if rows and rows[0].get("access_token"):
                    return rows[0]
            except Exception:
                continue
        return None

    def _persist_tokens(s: dict) -> None:
        if not (db and user_id):
            return
        payload = {
            "access_token":  s["access_token"],
            "refresh_token": s["refresh_token"],
            "expires_at":    s["expires_at"],
        }
        try:
            db.table("wearable_connections").update(payload) \
                .eq("user_id", user_id).eq("provider", "oura").execute()
        except Exception:
            pass
        try:
            db.table("oura_connections").update(payload) \
                .eq("user_id", user_id).execute()
        except Exception:
            pass

    now_ts = datetime.now(timezone.utc).timestamp()
    expires_at = session.get("expires_at", 0)
    if expires_at and now_ts > expires_at - 60:
        # This device's access token is expired. Another device may have
        # already refreshed — adopt the central copy if it's fresher.
        central = _central_tokens()
        if central:
            c_exp = central.get("expires_at") or 0
            try:
                c_exp = int(float(c_exp))
            except (TypeError, ValueError):
                c_exp = 0
            if c_exp > expires_at:
                session = {**session,
                           "access_token":  central["access_token"],
                           "refresh_token": central.get("refresh_token") or session.get("refresh_token"),
                           "expires_at":    c_exp}
                if now_ts <= c_exp - 60:
                    # Central token still valid — use it, refresh cookie.
                    return session["access_token"], session
                expires_at = c_exp  # central also expired — fall through to refresh

        # Token is expired or about to expire — refresh.
        # ONLY EVER PRESENT THE CENTRAL STORE'S REFRESH TOKEN (2026-12-28).
        # A device's session carries a copy of whatever tokens existed when it
        # signed in. After David signed in again through Oura, his other
        # device still held the previous pair; minutes later the brand-new
        # tokens in the central store were dead (access 401, refresh 400) with
        # no refresh of ours on record. Presenting a superseded refresh token
        # is the one thing here that can make Oura cancel the whole
        # authorization, so a session's own copy is used only when the
        # central store has no row for this user at all.
        rt = (central or {}).get("refresh_token") or (None if central else session.get("refresh_token"))
        if not rt:
            raise HTTPException(status_code=401, detail="Please reconnect Oura — session expired")
        # Catch the case where Oura's OAuth endpoint returns 400 (refresh
        # token invalidated: revoked access, rotated password, aged out —
        # or, most commonly, ANOTHER DEVICE already used it).
        tokens = None
        try:
            tokens = await oura_refresh(rt, OURA_CLIENT_ID, OURA_CLIENT_SECRET)
        except Exception as e:
            msg = str(e).lower()
            auth_err = "400" in msg or "401" in msg or "invalid_grant" in msg
            if not auth_err:
                # Non-auth error (Oura down, network blip) — surface as 502 so
                # the frontend shows a "backend waking up" message, not
                # "reconnect Oura" (which would be misleading).
                raise HTTPException(status_code=502, detail=f"Oura token refresh failed: {e}")
            # Another worker may have refreshed in the meantime — one retry
            # with the central store's CURRENT copy, never an older one.
            central = _central_tokens()
            c_rt = (central or {}).get("refresh_token")
            if c_rt and c_rt != rt:
                try:
                    tokens = await oura_refresh(c_rt, OURA_CLIENT_ID, OURA_CLIENT_SECRET)
                    rt = c_rt
                except Exception:
                    tokens = None
            if tokens is None:
                raise HTTPException(
                    status_code=401,
                    detail="Please reconnect Oura — your ring authorization expired.",
                )
        session = dict(session)  # make a copy so we can mutate
        session["access_token"]  = tokens["access_token"]
        session["refresh_token"] = tokens.get("refresh_token", rt)
        session["expires_at"]    = int(now_ts) + tokens.get("expires_in", 86400)
        _persist_tokens(session)
        return session["access_token"], session  # signal: cookie needs refresh
    return session.get("access_token"), None


def _build_trend(rm, slm, am, smm, days=30) -> list[dict]:
    now = datetime.now()
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    all_days = sorted(set(list(rm) + list(slm) + list(am)))
    result = []
    for day in all_days:
        if day < cutoff:
            continue
        s   = smm.get(day, {})
        rdy = rm.get(day, {})
        sl  = slm.get(day, {})
        act = am.get(day, {})
        tot = s.get("total")
        result.append({
            "date":       day,
            "readiness":  rdy.get("score"),
            "sleep":      sl.get("score"),
            "activity":   act.get("score"),
            "hrv":        s.get("hrv"),
            "rhr":        s.get("rhr"),
            "steps":      act.get("steps"),
            "total_hrs":  round(tot / 3600, 1) if tot else None,
            "temp_dev":   rdy.get("temp_dev"),
            "deep_min":   round(s.get("deep", 0) / 60) if s.get("deep") else None,
            "rem_min":    round(s.get("rem",  0) / 60) if s.get("rem")  else None,
            "efficiency": s.get("efficiency"),
            "active_cal": act.get("active_cal"),
        })
    return result


# ── Webhook background task ───────────────────────────────────────────────────

async def _refresh_oura_cache_for_user(oura_user_id: str) -> None:
    """
    Called in the background when Oura fires a webhook event.
    Looks up the user's stored tokens, refreshes them if expired,
    fetches the last 3 days of data, and writes to oura_daily_cache.
    """
    db = get_supabase()
    if not db:
        return

    try:
        # Oura's webhook sends ITS OWN user id (the personal id). We persist a
        # mapping + tokens in `oura_connections` (oura_user_id PK → BackNine
        # user_id + tokens). Reading it here is what makes webhooks actually land
        # — the old code read the empty, UUID-typed `wearable_connections` table
        # and silently no-op'd, so the cache only ever updated via the slow poll.
        res = (
            db.table("oura_connections")
            .select("user_id, access_token, refresh_token, expires_at")
            .eq("oura_user_id", str(oura_user_id))
            .execute()
        )
        rows = res.data or []
        if not rows:
            return
        conn = rows[0]
        backnine_uid = conn["user_id"]
        access_token = conn["access_token"]
        refresh_tok  = conn.get("refresh_token")
        expires_at   = conn.get("expires_at", 0)
        if not access_token:
            return  # mapping seeded but no tokens yet — fills on the user's next sign-in

        # Refresh token if expired
        if expires_at and datetime.now(timezone.utc).timestamp() > expires_at - 60:
            if not refresh_tok:
                return
            tokens = await oura_refresh(refresh_tok, OURA_CLIENT_ID, OURA_CLIENT_SECRET)
            access_token = tokens["access_token"]
            new_refresh  = tokens.get("refresh_token", refresh_tok)
            new_expires  = int(datetime.now(timezone.utc).timestamp()) + tokens.get("expires_in", 86400)
            db.table("oura_connections").update({
                "access_token":  access_token,
                "refresh_token": new_refresh,
                "expires_at":    new_expires,
            }).eq("oura_user_id", str(oura_user_id)).execute()

        # Fetch the last 3 days (catches any delayed processing on Oura's end)
        raw = await fetch_all(access_token, days=3)
        rm, slm, am, smm = parse_oura_data(raw)
        oc.store_days(backnine_uid, rm, slm, am, smm)

    except Exception:
        pass  # webhook handler already returned 200; swallow silently


# ── routes ────────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok", "ts": datetime.now(timezone.utc).isoformat()}


# ── Oura OAuth ────────────────────────────────────────────────────────────────

# ── Connecting Oura to the account you are already signed in to ─────────────
# 2026-12-25: Cyndi signed in with Apple, tapped "Connect Oura", and came back
# as a SECOND account — her name on one, her data on the other. Most "Connect
# Oura" buttons went to /auth/oura with nothing saying who was asking, so the
# callback minted a fresh oura_<id> identity. The one button that did say
# passed a bare ?link_user_id=<uuid>, which anyone who knew a player's id (it
# is in every friend's API responses) could have used to attach their own ring
# to that player's account and be signed in as them.
#
# Now the signed-in client asks for a one-time ticket over its normal
# authenticated API, and /auth/oura only links to the user a ticket proves.
# A bare link_user_id is honoured only when it matches.

_oura_link_tickets: dict = {}   # ticket → {"user_id", "ts"}; single use, 5 minutes


@app.post("/api/auth/oura-link-ticket")
def oura_link_ticket(request: Request):
    """One-time ticket that lets /auth/oura link the ring to THIS account."""
    session = _require_session(request)
    now = datetime.now(timezone.utc).timestamp()
    for k in [k for k, v in _oura_link_tickets.items() if now - v.get("ts", 0) > 300]:
        _oura_link_tickets.pop(k, None)
    ticket = secrets.token_urlsafe(24)
    _oura_link_tickets[ticket] = {"user_id": session["user_id"], "ts": now}
    return {"ticket": ticket}


def _signed_in_user_for_link(request: Request, ticket: Optional[str]) -> Optional[str]:
    """Who is asking to connect a ring, as proven by a one-time ticket."""
    if ticket:
        t = _oura_link_tickets.pop(ticket, None)
        if t and datetime.now(timezone.utc).timestamp() - t.get("ts", 0) <= 300:
            return t.get("user_id")
    # Deliberately NOT the session cookie: a cookie says who used this browser
    # last, not that they asked to link. On a shared computer a second person
    # tapping "Sign in with Oura" would have had their ring attached to the
    # first person's account.
    return None


@app.get("/auth/oura")
def oura_auth_start(request: Request, response: Response, link_user_id: str = None, ticket: str = None):
    """
    Redirect the user to Oura's OAuth authorization page.
    When the request carries a one-time ticket from a signed-in client, the
    ring is linked to that account instead of minting a new
    oura_xxx identity. `link_user_id` alone proves nothing and is ignored
    unless it matches the proven user.
    """
    if not OURA_CLIENT_ID:
        raise HTTPException(status_code=500, detail="OURA_CLIENT_ID not configured")
    proven = _signed_in_user_for_link(request, ticket)
    if link_user_id and link_user_id != proven:
        log.warning("oura connect: unproven link_user_id ignored (%s)", str(link_user_id)[:10])
    state = secrets.token_urlsafe(24)
    _oauth_states[state] = {
        "ts":             datetime.now(timezone.utc).timestamp(),
        "link_user_id":   proven,         # None for fresh Oura-only logins
    }
    url = build_auth_url(OURA_CLIENT_ID, OURA_REDIRECT_URI, state)
    return RedirectResponse(url)


def _account_has_history(db, user_id: str) -> bool:
    """Does this account hold wearable data of its own?"""
    for table in ("apple_health_daily", "oura_daily_cache", "device_readings"):
        try:
            if db.table(table).select("user_id").eq("user_id", user_id).limit(1).execute().data:
                return True
        except Exception:
            pass
    return False


def _merge_empty_account_into(db, empty_id: str, keep_id: str) -> None:
    """Fold a just-created, data-less account into the account that already
    owns this ring: its sign-in identities, name, league memberships and
    friendships. Every step is best-effort and logged; nothing is deleted
    except a league-of-one the app made automatically."""
    log.warning("account merge: %s → %s (ring already belonged to the second)", empty_id[:12], keep_id[:12])
    try:   # future Apple / Google / email sign-ins land on the kept account
        db.table("linked_identities").update({"user_id": keep_id}).eq("user_id", empty_id).execute()
    except Exception:
        log.exception("account merge: identities")
    try:   # the name she typed, if the kept account has none
        src = db.table("user_profiles").select("name").eq("user_id", empty_id).limit(1).execute().data
        dst = db.table("user_profiles").select("name").eq("user_id", keep_id).limit(1).execute().data
        nm = ((src or [{}])[0].get("name") or "").strip()
        if nm and not ((dst or [{}])[0].get("name") or "").strip():
            db.table("user_profiles").upsert({"user_id": keep_id, "name": nm}, on_conflict="user_id").execute()
    except Exception:
        log.exception("account merge: name")
    try:   # leagues: bring real memberships across, drop the automatic league of one
        for g in lg.leagues_of(db, empty_id):
            info = lg.group_info(db, g)
            solo_auto = bool(info.get("auto_created")) and lg.group_member_ids(db, g) == [empty_id]
            lg.leave_group(db, empty_id, g)
            if solo_auto:
                db.table("league_groups").delete().eq("id", g).execute()
            else:
                lg.add_member(db, keep_id, g)
                if info.get("owner_user_id") == empty_id:
                    db.table("league_groups").update({"owner_user_id": keep_id}).eq("id", g).execute()
    except Exception:
        log.exception("account merge: leagues")
    try:   # friendships: re-make each one for the kept account, then retire the old row
        rows = (db.table("friendships").select("*").eq("user_id_a", empty_id).is_("deleted_at", "null").execute().data or []) + \
               (db.table("friendships").select("*").eq("user_id_b", empty_id).is_("deleted_at", "null").execute().data or [])
        keep_name = _display_name_for(keep_id)
        for r in rows:
            other = r["user_id_b"] if r["user_id_a"] == empty_id else r["user_id_a"]
            other_name = r.get("user_b_name") if r["user_id_a"] == empty_id else r.get("user_a_name")
            if other != keep_id:
                frd._create_friendship(db, other, other_name or "Friend", keep_id, keep_name)
            db.table("friendships").update({"deleted_at": datetime.now(timezone.utc).isoformat()}) \
              .eq("user_id_a", r["user_id_a"]).eq("user_id_b", r["user_id_b"]).execute()
    except Exception:
        log.exception("account merge: friendships")


def _resolve_oura_user(oura_pid: str) -> Optional[str]:
    """Return the BackNine user_id already mapped to this Oura personal id, if any.

    Lets a returning user (especially one who later linked a Supabase account)
    resolve to their existing identity instead of a fresh oura_<pid>. Returns
    None for a brand-new Oura account."""
    db = get_supabase()
    if not db:
        return None
    try:
        res = (
            db.table("oura_connections")
            .select("user_id")
            .eq("oura_user_id", str(oura_pid))
            .limit(1)
            .execute()
        )
        rows = res.data or []
        return rows[0]["user_id"] if rows else None
    except Exception:
        return None


@app.get("/auth/oura/callback")
async def oura_auth_callback(
    request: Request,
    code: str = None,
    state: str = None,
    error: str = None,
    iss: str = None,
):
    """Handle the OAuth callback from Oura."""
    import traceback
    try:
        if error:
            return RedirectResponse(f"{FRONTEND_URL}/connect?error={error}")

        if not code or not state:
            return JSONResponse({"error": "missing code or state", "params": dict(request.query_params)})

        # Consume state nonce — and REFUSE a callback whose state we do not
        # hold (2026-12-29). Twice in two days a fresh Oura sign-in worked for
        # a few minutes and then died: access token 401, refresh token 400,
        # with no refresh of ours on record (David 12-28 08:53, Cyndi 12-29
        # 08:33). An authorization code may be redeemed once; OAuth servers
        # revoke every token issued from a code that is presented again. This
        # handler used to exchange whatever code arrived, so a reloaded
        # callback URL (a restored Safari tab after the app took over, a
        # back-button, a retry) re-sent the code and cancelled the sign-in
        # that had just succeeded. A state is single-use and lives 15 minutes;
        # anything else is sent to the dashboard without touching Oura.
        state_data = _oauth_states.pop(state, None)
        _now_ts = datetime.now(timezone.utc).timestamp()
        for _k in [k for k, v in _oauth_states.items()
                   if isinstance(v, dict) and _now_ts - v.get("ts", 0) > 900]:
            _oauth_states.pop(_k, None)
        if not isinstance(state_data, dict) or _now_ts - state_data.get("ts", 0) > 900:
            log.warning("oura callback: unknown or reused state — code NOT exchanged")
            try:
                _db = get_supabase()
                if _db:
                    await asyncio.to_thread(lambda: _db.table("ops_events").insert(
                        {"kind": "oura_callback_replay_blocked", "detail": {"had_state": bool(state_data)}}).execute())
            except Exception:
                pass
            return RedirectResponse(f"{FRONTEND_URL}/dashboard")
        link_user_id  = state_data.get("link_user_id")

        # Exchange code for tokens
        tokens = await exchange_code(code, OURA_CLIENT_ID, OURA_CLIENT_SECRET, OURA_REDIRECT_URI)

        access_token  = tokens["access_token"]
        refresh_tok   = tokens.get("refresh_token")
        expires_in    = tokens.get("expires_in", 86400)
        expires_at    = int(datetime.now(timezone.utc).timestamp()) + expires_in

        # Determine user_id:
        # • If linking to an existing Supabase account, use that UUID and
        #   store the Oura personal ID so we can resolve it later.
        # • If signing in with Oura directly, look up whether this Oura account
        #   was previously linked to a Supabase UUID (via oura_user_id column).
        #   If found, use the Supabase UUID so ALL data (meals, weight, labs,
        #   challenges, etc.) stays under one identity across devices.
        # • Otherwise fall back to oura_<oura_user_id> (legacy).
        try:
            personal = await fetch_personal_info(access_token)
            oura_pid = str(personal["id"])     # Oura's stable personal user ID
        except Exception:
            oura_pid = None

        mapped = _resolve_oura_user(oura_pid) if oura_pid else None
        if link_user_id and mapped and mapped != link_user_id:
            # This ring already belongs to another BackNine account (2026-12-25).
            # A signed-in account with no data of its own is the newcomer who
            # signed up twice: fold it into the ring's account and continue as
            # that. An account WITH its own history keeps its identity and the
            # ring moves to it (the old link behaviour).
            _db = get_supabase()
            if _db and not _account_has_history(_db, link_user_id):
                await asyncio.to_thread(_merge_empty_account_into, _db, link_user_id, mapped)
                user_id = mapped
            else:
                user_id = link_user_id
        elif link_user_id:
            # Connecting Oura from a signed-in account — the ring joins that account.
            user_id = link_user_id
        elif oura_pid:
            # Direct Oura sign-in. Identity is deterministic — oura_<pid> — and
            # stable across devices because oura_pid is constant per Oura account.
            # If this account is already mapped to a canonical id (e.g. a later
            # Supabase link) in oura_connections, reuse it so all data stays under
            # one identity.
            user_id = mapped or f"oura_{oura_pid}"
        else:
            # personal_info failed (after retries) and this isn't a Supabase link.
            # Do NOT mint a random hash-of-token fallback id — that gave the user a
            # brand-new account on every new browser and forced re-onboarding.
            # Bounce them back to retry instead of silently fragmenting their data.
            return RedirectResponse(f"{FRONTEND_URL}/?error=oura_verify_failed")

        session_data = {
            "user_id":       user_id,
            "provider":      "oura",
            "access_token":  access_token,
            "refresh_token": refresh_tok,
            "expires_at":    expires_at,
        }

        # Supabase — best effort only
        # Store oura_user_id so that direct Oura sign-ins on other devices
        # can resolve back to this user's canonical Supabase UUID.
        try:
            db = get_supabase()
            if db:
                row = {
                    "user_id":      user_id,
                    "provider":     "oura",
                    "access_token": access_token,
                    "refresh_token": refresh_tok,
                    "expires_at":   expires_at,
                }
                if oura_pid:
                    row["oura_user_id"] = str(oura_pid)
                db.table("wearable_connections").upsert(row).execute()
        except Exception:
            pass

        # Persist the canonical Oura connection (oura_user_id → user_id + tokens).
        # This is the table the webhook handler reads to refresh the cache on push,
        # AND the stable mapping that lets a returning user resolve to the same
        # BackNine id on any device. Keyed on oura_user_id (the Oura personal id).
        if oura_pid:
            try:
                db = get_supabase()
                if db:
                    db.table("oura_connections").upsert({
                        "oura_user_id":  oura_pid,
                        "user_id":       user_id,
                        "access_token":  access_token,
                        "refresh_token": refresh_tok,
                        "expires_at":    expires_at,
                        "updated_at":    datetime.now(timezone.utc).isoformat(),
                    }).execute()
            except Exception:
                pass

        # New-member par (2026-10-17): once the first dashboard load has
        # filled the Oura cache, backfill 35 days of Health Span history so
        # the League gives them a real par from day one.
        try:
            _schedule_healthspan_backfill(session_data.get("user_id"), delay_s=120)
        except Exception:
            pass

        # Pass token in URL for cross-origin compatibility (Vercel + Render)
        jwt_token = _encode_session(session_data)
        redirect = RedirectResponse(f"{FRONTEND_URL}/dashboard?token={jwt_token}")
        _set_session_cookie(redirect, session_data)  # also set cookie as fallback
        return redirect

    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc), "trace": traceback.format_exc()})


@app.post("/auth/session")
def exchange_supabase_for_session(request: Request, response: Response):
    """Exchange a Supabase access token (sent as `Authorization: Bearer`)
    for a long-lived BackNine session — the same shape Oura's OAuth flow
    produces. Returns the new JWT in the response body AND sets it as
    the HttpOnly session cookie (Secure + SameSite=None, 30 days).

    Why: Supabase's access tokens are short-lived (~1h) and we weren't
    using the refresh-token flow, so non-Oura users got bounced to the
    login screen the next day. After this exchange runs, BackNine's
    own session takes over and the Supabase token is no longer used.

    Identity resolution (David 2026-07-30): before minting a session,
    check public.linked_identities for a row matching this provider +
    provider_sub. If found, use that row's user_id — this is how
    "Sign in with Apple after linking to an Oura account" resolves
    back to the Oura user_id instead of creating a fresh account.
    If not found, the Supabase UUID becomes the canonical user_id
    and a linked_identities row is created recording this as the
    user's first identity.
    """
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Supabase token")
    supa_token = auth[7:]
    claims = _verify_supabase_jwt(supa_token)
    if not claims or not claims.get("sub"):
        raise HTTPException(status_code=401, detail="Invalid Supabase token")

    supa_sub  = claims["sub"]
    supa_mail = (claims.get("email") or "").strip().lower() or None
    # Provider from Supabase's app_metadata — 'apple', 'google', 'email', etc.
    provider  = (claims.get("app_metadata") or {}).get("provider") or "supabase"
    # For OAuth providers the actual identity id is in app_metadata.provider_id
    # (e.g. Apple's `sub`). Fall back to Supabase's own UUID for email/password
    # users, where the Supabase user IS the identity.
    #
    # For third-party providers (Apple, Google), the JWT's `sub` claim is
    # the SUPABASE UUID, not the third-party's real sub. Supabase JWTs do
    # not include the third-party sub in `app_metadata.provider_id`
    # despite older docs suggesting they might — the real sub lives on
    # the user's `identities[]` record and requires the admin API to
    # fetch. If we naively use `supa_sub` as `provider_sub` for Apple,
    # every SIWA login writes a unique (apple, supabase_uuid) row and
    # never matches a prior link, so users get a fresh account each
    # login. See linked_identities audit David 2026-08-06.
    provider_sub = str((claims.get("app_metadata") or {}).get("provider_id") or supa_sub)

    # Resolve to a canonical BackNine user_id via linked_identities.
    resolved_user_id = supa_sub
    sb = get_supabase()
    if sb:
        # ── Step 1: pull the REAL third-party sub from Supabase's
        # identities table via admin API. Only needed for non-supabase
        # providers; for the plain email/password path, supa_sub already
        # is the identity.
        if provider != "supabase":
            try:
                admin_user = sb.auth.admin.get_user_by_id(supa_sub)
                # admin_user.user.identities is a list of {provider, id/sub, ...}
                u = getattr(admin_user, "user", None) or admin_user
                identities = getattr(u, "identities", None) or []
                for ident in identities:
                    ident_provider = (getattr(ident, "provider", None)
                                      or (ident.get("provider") if isinstance(ident, dict) else None))
                    if ident_provider != provider:
                        continue
                    # Supabase names this field variously across SDK
                    # versions: `.id`, `.identity_id`, or in
                    # identity_data["sub"]. Try all in order.
                    real_sub = (
                        getattr(ident, "id", None)
                        or (ident.get("id") if isinstance(ident, dict) else None)
                        or getattr(ident, "identity_id", None)
                    )
                    if not real_sub:
                        idata = (getattr(ident, "identity_data", None)
                                 or (ident.get("identity_data") if isinstance(ident, dict) else None)
                                 or {})
                        real_sub = idata.get("sub") or idata.get("provider_id")
                    if real_sub:
                        provider_sub = str(real_sub)
                        break
            except Exception:
                log.exception("failed to fetch real provider_sub for %s via admin API", supa_sub)

        # ── Step 2: exact (provider, provider_sub) match.
        try:
            hit = (sb.table("linked_identities")
                     .select("user_id")
                     .eq("provider", provider)
                     .eq("provider_sub", provider_sub)
                     .limit(1)
                     .execute())
            if hit.data:
                resolved_user_id = hit.data[0]["user_id"]
            else:
                # ── Step 3: email fallback. If we couldn't fetch a real
                # provider_sub (admin API blocked, SDK shape mismatch,
                # etc.), a returning user still needs to land on their
                # existing account. Match by verified email against any
                # prior link for the same provider. Only trust this when
                # the JWT's email is present + we have a unique hit.
                emailed = None
                if supa_mail:
                    same_email = (sb.table("linked_identities")
                                    .select("user_id, provider_sub")
                                    .eq("provider", provider)
                                    .eq("email", supa_mail)
                                    .limit(2)
                                    .execute())
                    if same_email.data and len(same_email.data) == 1:
                        emailed = same_email.data[0]["user_id"]

                if emailed:
                    resolved_user_id = emailed
                    log.info(
                        "linked_identities: email-fallback resolved provider=%s email=%s to user_id=%s",
                        provider, supa_mail, emailed,
                    )
                else:
                    # Genuinely first time we've seen this identity.
                    # Record it under the Supabase UUID as canonical.
                    sb.table("linked_identities").insert({
                        "user_id":       supa_sub,
                        "provider":      provider,
                        "provider_sub":  provider_sub,
                        "email":         supa_mail,
                        "provider_name": (claims.get("user_metadata") or {}).get("name"),
                    }).execute()
        except Exception:
            # Never fail auth over the link table — degrade gracefully.
            log.exception("linked_identities resolve failed for %s", supa_sub)

    session_data = {
        "user_id":  resolved_user_id,
        "provider": "supabase",
        # No access_token / refresh_token / expires_at — BackNine's session
        # is self-contained. Wearable connections are tracked separately.
    }
    bn_token = _encode_session(session_data)
    _set_session_cookie(response, session_data)
    return {"token": bn_token, "user_id": resolved_user_id}


# ── Identity linking (David 2026-07-30, task #142) ───────────────────────
#
# Users can have multiple auth methods (Oura + Apple + Google + email)
# all pointing to a single BackNine user_id. The linked_identities table
# is the join. These endpoints let the app list current links, add new
# ones, and (defensively) remove them.

@app.get("/api/account/linked-identities")
def api_linked_identities(request: Request):
    """List every auth identity linked to the current user. Powers the
    'Connected accounts' section on the Profile page."""
    session = _require_session(request)
    user_id = session["user_id"]
    sb = get_supabase()
    if not sb:
        return {"identities": []}
    try:
        res = (sb.table("linked_identities")
                 .select("id, provider, provider_sub, email, provider_name, linked_at")
                 .eq("user_id", user_id)
                 .order("linked_at", desc=False)
                 .execute())
        return {"identities": res.data or []}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/account/link/apple")
async def api_link_apple(request: Request):
    """Link an Apple ID to the current authenticated user.

    The frontend runs its own Sign in with Apple flow (via Supabase, so
    we get a real session out the other side), captures the Supabase
    token, and POSTs it here as `Authorization: Bearer <token>` along
    with the user's normal BackNine session cookie. We verify the
    Supabase token, extract Apple's `sub`, and insert a row linking
    Apple's identity to the current user_id.

    Guardrail: if this Apple ID is already linked to a DIFFERENT user,
    reject the request. Silent-merge across users is dangerous (data
    theft vector) — the user has to unlink from the other account first.
    """
    session = _require_session(request)
    current_user_id = session["user_id"]

    # Extract & verify the second Supabase token that carries the Apple
    # identity we want to link.
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=400, detail="Missing Supabase Apple token")
    supa_token = auth[7:]
    claims = _verify_supabase_jwt(supa_token)
    if not claims or not claims.get("sub"):
        raise HTTPException(status_code=401, detail="Invalid Supabase token")

    provider = (claims.get("app_metadata") or {}).get("provider")
    if provider != "apple":
        raise HTTPException(status_code=400, detail=f"Expected an Apple identity, got {provider!r}")

    provider_sub = str((claims.get("app_metadata") or {}).get("provider_id") or claims["sub"])
    email        = (claims.get("email") or "").strip().lower() or None
    name         = (claims.get("user_metadata") or {}).get("name")

    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=503, detail="Storage unavailable")

    # Check whether this Apple identity is already linked somewhere.
    try:
        existing = (sb.table("linked_identities")
                      .select("user_id")
                      .eq("provider", "apple")
                      .eq("provider_sub", provider_sub)
                      .limit(1)
                      .execute())
        if existing.data:
            other_user_id = existing.data[0]["user_id"]
            if other_user_id == current_user_id:
                return {"status": "already_linked"}
            raise HTTPException(
                status_code=409,
                detail="This Apple ID is already linked to another BackNine account. "
                       "Sign in with that account and unlink it first, then try again.",
            )
    except HTTPException:
        raise
    except Exception:
        pass

    try:
        row = sb.table("linked_identities").insert({
            "user_id":       current_user_id,
            "provider":      "apple",
            "provider_sub":  provider_sub,
            "email":         email,
            "provider_name": name,
        }).execute()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "linked", "identity": (row.data or [None])[0]}


@app.delete("/api/account/link/{link_id}")
def api_unlink_identity(link_id: str, request: Request):
    """Remove a linked identity. Guard: refuse to remove the LAST
    remaining identity (would lock the user out with no way back in)."""
    session = _require_session(request)
    user_id = session["user_id"]
    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=503, detail="Storage unavailable")

    try:
        # Verify this link belongs to the current user + count total
        mine = (sb.table("linked_identities")
                  .select("id, provider")
                  .eq("user_id", user_id)
                  .execute())
        rows = mine.data or []
        if not any(r["id"] == link_id for r in rows):
            raise HTTPException(status_code=404, detail="Identity link not found")
        if len(rows) <= 1:
            raise HTTPException(
                status_code=400,
                detail="Can't remove your only remaining sign-in method — "
                       "connect another one first.",
            )
        sb.table("linked_identities").delete().eq("id", link_id).eq("user_id", user_id).execute()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "unlinked"}


@app.post("/auth/logout")
def logout(response: Response):
    # CRITICAL: delete_cookie() must mirror the attributes used by set_cookie().
    # The session cookie is set with samesite="none", secure=True, httponly=True,
    # path="/". A bare delete_cookie() emits a Set-Cookie with samesite default
    # (Lax) and secure=False — browsers (especially Safari on iOS) treat that as
    # a DIFFERENT cookie, so they don't actually clear the original. Result: the
    # user "logs out" but the cookie persists, next request re-authenticates,
    # and they bounce right back into the previous session. This bit us on
    # mobile when switching between accounts.
    response.delete_cookie(
        key=_session_cookie_name(),
        path="/",
        httponly=True,
        secure=True,
        samesite="none",
    )
    return {"status": "logged_out"}


# ── Oura Webhooks ─────────────────────────────────────────────────────────────

@app.get("/webhooks/oura")
def oura_webhook_verify(challenge: str = None, verification_token: str = None):
    """
    Oura calls this GET with ?challenge=xxx when registering a subscription
    to confirm the endpoint is live. Echo the challenge back as JSON.
    """
    if challenge:
        return {"challenge": challenge}
    # Fallback: some Oura versions send verification_token instead
    if verification_token:
        return {"verification_token": verification_token}
    raise HTTPException(status_code=400, detail="No challenge or verification_token provided")


@app.post("/webhooks/oura")
async def oura_webhook_event(request: Request, background_tasks: BackgroundTasks):
    """
    Oura POSTs here when new health data is ready for any user of the app.
    We respond 200 immediately and refresh that user's cache in the background.

    Payload shape:
      { "event_type": "create",
        "data_type":  "daily_readiness",
        "object_id":  "...",
        "user_id":    "<oura-user-id>",
        "event_timestamp": "2026-04-17T..." }
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    oura_user_id = body.get("user_id")
    if oura_user_id:
        background_tasks.add_task(_refresh_oura_cache_for_user, oura_user_id)

    return {"status": "ok"}


# ── Admin — webhook management ────────────────────────────────────────────────

def _check_admin(request: Request) -> None:
    if not ADMIN_KEY:
        raise HTTPException(status_code=500, detail="ADMIN_KEY not configured")
    if request.headers.get("X-Admin-Key", "") != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Forbidden")


# Owner identification for in-app admin views (e.g. the gear demand panel).
# Admin if the signed-in email is in ADMIN_EMAILS, or the user_id is in
# ADMIN_USER_IDS. Defaults to the project owner so it works out of the box.
ADMIN_EMAILS = {
    e.strip().lower()
    for e in os.getenv("ADMIN_EMAILS", "dbarad@yahoo.com").split(",")
    if e.strip()
}
ADMIN_USER_IDS = {
    i.strip()
    for i in os.getenv("ADMIN_USER_IDS", "").split(",")
    if i.strip()
}


def _is_admin(session: dict) -> bool:
    email = (session.get("email") or "").strip().lower()
    if email and email in ADMIN_EMAILS:
        return True
    if str(session.get("user_id") or "") in ADMIN_USER_IDS:
        return True
    return False


@app.post("/admin/oura/register-webhook")
async def register_oura_webhook(request: Request):
    """
    One-time call to register BackNine's webhook subscriptions with Oura.
    Run once after deploying; Oura will then push events for all users.

    Call with:  curl -X POST https://<backend>/admin/oura/register-webhook \\
                     -H "X-Admin-Key: <ADMIN_KEY>"
    """
    _check_admin(request)
    if not OURA_WEBHOOK_TOKEN:
        raise HTTPException(status_code=500, detail="OURA_WEBHOOK_TOKEN not configured")

    import httpx
    callback_url = f"{BACKEND_URL}/webhooks/oura"

    # Subscribe to the four data types that matter for BackNine
    data_types = ["daily_readiness", "daily_sleep", "daily_activity", "sleep"]
    results = []

    async with httpx.AsyncClient(timeout=15) as client:
        for dt in data_types:
            r = await client.post(
                "https://api.ouraring.com/v2/webhook/subscription",
                headers={
                    "x-client-id":     OURA_CLIENT_ID,
                    "x-client-secret": OURA_CLIENT_SECRET,
                    "Content-Type":    "application/json",
                },
                json={
                    "callback_url":       callback_url,
                    "event_type":         "create",
                    "data_type":          dt,
                    "verification_token": OURA_WEBHOOK_TOKEN,
                },
            )
            results.append({
                "data_type": dt,
                "status":    r.status_code,
                "response":  r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text,
            })

    return {"callback_url": callback_url, "subscriptions": results}


@app.get("/admin/oura/webhook-subscriptions")
async def list_oura_webhook_subscriptions(request: Request):
    """List all active Oura webhook subscriptions for this app."""
    _check_admin(request)

    import httpx

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(
            "https://api.ouraring.com/v2/webhook/subscription",
            headers={
                "x-client-id":     OURA_CLIENT_ID,
                "x-client-secret": OURA_CLIENT_SECRET,
            },
        )
        return r.json()


# ── The Sunday text (David 2026-09-22) ─────────────────────────────────
# Coach Al goes to where the guys already are. See scoreboard.py.
#   GET  /admin/scoreboard/preview  → the text that WOULD go out (no send)
#   POST /admin/scoreboard/send     → compose + SMS every SCOREBOARD_RECIPIENT
# Both gated by X-Admin-Key. The GitHub Actions cron in
# .github/workflows/sunday-scoreboard.yml calls send every Sunday 5pm PT.

@app.get("/admin/scoreboard/preview")
async def scoreboard_preview(request: Request):
    _check_admin(request)
    import scoreboard as scb
    built = scb.build()
    return {"recipients": [f"…{p[-4:]}" for _, p in scb.recipients()], **built}


@app.get("/scoreboard/text", response_class=PlainTextResponse)
async def scoreboard_text(request: Request):
    """Plain-text scoreboard for the iOS Shortcut delivery path (David
    2026-09-22): Twilio trial accounts can't send free-form SMS anymore
    (error 572006), and upgrading means 10DLC registration — so the
    text goes out as an iMessage from David's phone into a real group
    thread instead. Gated by its own read-only token (SCOREBOARD_TOKEN)
    so the admin key never lives in a Shortcut."""
    token = os.getenv("SCOREBOARD_TOKEN", "")
    if not token or request.headers.get("X-Scoreboard-Token", "") != token:
        raise HTTPException(status_code=403, detail="Forbidden")
    import scoreboard as scb
    return scb.build()["text"]


# ── Push notifications (David 2026-09-24) ───────────────────────────────
# See push.py. The phone registers its APNs token after the user grants
# permission; the two senders below are called by GitHub Actions crons
# (.github/workflows/push-*.yml) — morning teaser daily, scoreboard Sunday.

@app.post("/api/push/register")
async def push_register(request: Request):
    session = _require_session(request)
    body = await request.json()
    token = (body.get("token") or "").strip()
    if not token or len(token) > 256:
        raise HTTPException(status_code=400, detail="token required")
    import push
    try:
        push.register_token(session["user_id"], token, (body.get("platform") or "ios")[:16])
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not register: {e}")
    return {"ok": True}


@app.post("/admin/push/test")
async def push_test(request: Request):
    """Send a test push to one user: {"user_id": "...", "title": "...", "body": "..."}."""
    _check_admin(request)
    body = await request.json()
    import push
    return await push.send_to_user(
        body.get("user_id", ""), body.get("title") or "BackNine", body.get("body") or "Test push.",
    )


@app.post("/admin/push/morning")
async def push_morning(request: Request):
    """Daily 7am teaser to every registered user: today's readiness + sleep
    from the cache and a nudge to open the briefing. Cheap — no Claude
    call. The full briefing push comes later if this earns its keep."""
    _check_admin(request)
    import push
    today = _user_local_today_iso(request)
    results = {}
    for uid in push.all_user_ids():
        try:
            rm, slm, _am, _smm = oc.get_days(uid, days=2)
            rdy = (rm.get(today) or {}).get("score")
            slp = (slm.get(today) or {}).get("score")
            if rdy is None and slp is None:
                ah_day = ah.get_day(uid, today) or {}
                slp_h = ah_day.get("sleep_hours")
                body = (f"Slept {slp_h:.1f} h. Coach Al's briefing is ready." if slp_h
                        else "Coach Al's briefing is ready.")
            else:
                bits = []
                if rdy is not None: bits.append(f"Readiness {int(rdy)}")
                if slp is not None: bits.append(f"sleep {int(slp)}")
                body = ", ".join(bits) + ". Coach Al's briefing is ready."
            results[uid[:8]] = await push.send_to_user(
                uid, "Good morning", body, data={"route": "briefing"}, collapse_id="morning",
            )
        except Exception as e:
            results[uid[:8]] = {"error": str(e)[:120]}
    return {"date": today, "results": results}


@app.post("/admin/push/scoreboard")
async def push_scoreboard(request: Request):
    """Monday morning: push the final card for the week that just
    ended, net of par, to that week's league members."""
    _check_admin(request)
    import push
    import scoreboard as scb
    t = _league_today()
    sunday = t - timedelta(days=(t.weekday() + 1) % 7)
    week_start = (sunday - timedelta(days=6)).isoformat()
    ids = scb.league_member_ids(get_supabase(), week_start) or None
    built = scb.build(today=sunday, ids=ids)
    rows = built["rows"]
    if not rows:
        raise HTTPException(status_code=400, detail="no recipients")
    def _h(r):
        if r.get("net") is None:
            return f"{r['name']} {r['score'] if r['score'] is not None else '—'}"
        return f"{r['name']} {'+' if r['net'] > 0 else ''}{r['net']}"
    standings = " · ".join(_h(r) for r in rows)
    results = {}
    for r in rows:
        results[r["name"]] = await push.send_to_user(
            r["user_id"], f"Final card — {built['week_label']}",
            f"{standings}. {r['line']}", data={"route": "league", "w": week_start}, collapse_id="scoreboard",
        )
    return {"week_label": built["week_label"], "results": results}


# ── Link taps + the Coffee Tab (David 2026-10-07) ────────────────────────
# "How do we make the texts drive usage?" Two honest mechanisms: a tagged
# link in the Sunday text (measurable app opens) and stakes that live only
# in the app (the coffee ledger). Both are instrumented through app_events.

@app.post("/api/events")
async def post_event(request: Request):
    """Lightweight client event: {"event": "link_tap", "meta": {...}}."""
    session = _require_session(request)
    body = await request.json()
    ev = (body.get("event") or "").strip()[:64]
    if not ev:
        raise HTTPException(status_code=400, detail="event required")
    db = get_supabase()
    if db:
        try:
            db.table("app_events").insert({
                "user_id": session["user_id"], "event": ev,
                "meta": body.get("meta") if isinstance(body.get("meta"), dict) else None,
            }).execute()
        except Exception:
            pass
    return {"ok": True}


def _coffee_rows_for(user_id: str) -> list[dict]:
    db = get_supabase()
    if not db:
        return []
    try:
        res = (db.table("coffee_ledger").select("*")
                 .or_(f"loser_user_id.eq.{user_id},winner_user_id.eq.{user_id}")
                 .order("week_start", desc=True).limit(26).execute())
        return res.data or []
    except Exception:
        return []


@app.get("/api/coffee")
def get_coffee(request: Request):
    """The Coffee Tab: every week's loser/winner among the foursome, with
    running totals of coffees owed and a settled flag."""
    session = _require_session(request)
    uid = session["user_id"]
    rows = _coffee_rows_for(uid)
    ids = sorted({r["loser_user_id"] for r in rows} | {r["winner_user_id"] for r in rows})
    names = lg._names_for(get_supabase(), ids) if ids else {}
    owed: dict[str, int] = {}   # user_id → coffees still owed
    for r in rows:
        if not r.get("settled_at"):
            owed[r["loser_user_id"]] = owed.get(r["loser_user_id"], 0) + 1
    return {
        "weeks": [{
            "id": r["id"], "week_start": r["week_start"],
            "loser":  {"user_id": r["loser_user_id"],  "name": names.get(r["loser_user_id"], "Friend"),  "score": r.get("loser_score")},
            "winner": {"user_id": r["winner_user_id"], "name": names.get(r["winner_user_id"], "Friend"), "score": r.get("winner_score")},
            "settled_at": r.get("settled_at"),
        } for r in rows],
        "owed": [{"user_id": k, "name": names.get(k, "Friend"), "count": v} for k, v in sorted(owed.items(), key=lambda kv: -kv[1])],
    }


@app.post("/api/coffee/{row_id}/settle")
def settle_coffee(row_id: int, request: Request):
    session = _require_session(request)
    uid = session["user_id"]
    db = get_supabase()
    if not db:
        raise HTTPException(status_code=500, detail="db unavailable")
    res = db.table("coffee_ledger").select("*").eq("id", row_id).limit(1).execute()
    row = (res.data or [None])[0]
    if not row or uid not in (row["loser_user_id"], row["winner_user_id"]):
        raise HTTPException(status_code=404, detail="not your tab")
    db.table("coffee_ledger").update({"settled_at": datetime.now(timezone.utc).isoformat()}).eq("id", row_id).execute()
    return {"ok": True}


_BACKFILL_LAST: dict = {}


def _schedule_healthspan_backfill(user_id: Optional[str], delay_s: int = 0) -> None:
    """Run healthspan.backfill_history in a background thread, at most
    once per user per 6 hours."""
    import threading, time as _time
    if not user_id:
        return
    now = _time.time()
    if now - _BACKFILL_LAST.get(user_id, 0) < 6 * 3600:
        return
    _BACKFILL_LAST[user_id] = now

    def _run():
        try:
            if delay_s:
                _time.sleep(delay_s)
            n = hspan.backfill_history(user_id, days=35)
            log.info("healthspan backfill: %s wrote %d day(s)", user_id[:12], n)
        except Exception:
            log.exception("healthspan backfill thread failed for %s", user_id)
    threading.Thread(target=_run, daemon=True).start()


@app.post("/admin/healthspan/backfill")
async def healthspan_backfill(request: Request, user_id: Optional[str] = None, days: int = 35):
    """Backfill Health Span history from device data (new-member par).
    One user, or everyone with device data in the last 7 days."""
    _check_admin(request)
    db = get_supabase()
    ids: set[str] = set()
    if user_id:
        ids.add(user_id)
    else:
        from datetime import date as _d
        since = (_d.today() - timedelta(days=7)).isoformat()
        for table in ("apple_health_daily", "oura_daily_cache"):
            try:
                res = db.table(table).select("user_id").gte("date", since).execute()
                ids |= {r["user_id"] for r in (res.data or []) if r.get("user_id")}
            except Exception:
                pass
    out = {}
    for uid in sorted(ids):
        out[uid[:12]] = hspan.backfill_history(uid, days=max(7, min(int(days), 120)))
    return {"users": len(ids), "written": out}


LEAGUE_TZ = "America/Los_Angeles"   # the clock the week closes on (David 2026-10-31)


def _league_today() -> date:
    from zoneinfo import ZoneInfo
    return datetime.now(tz=ZoneInfo(LEAGUE_TZ)).date()


def _snapshot_healthspan_all(dates: list[str]) -> dict:
    """Persist the Health Span snapshot for every user with recent
    sensor data, for each date given — no app open required. Runs
    from the 20-minute server loop for yesterday and today (David
    2026-10-31: the Sunday card used to be frozen at 3 PM by a GitHub
    cron, with a seventh of the week still being played; now Sunday's
    row keeps updating until the week is actually over and the Monday
    text reads a finished day). Each date is an as-of computation."""
    db = get_supabase()
    if not db or not dates:
        return {}
    since = (date.fromisoformat(max(dates)) - timedelta(days=7)).isoformat()
    ids: set[str] = set()
    for table in ("apple_health_daily", "oura_daily_cache"):
        try:
            res = db.table(table).select("user_id").gte("date", since).execute()
            ids |= {r["user_id"] for r in (res.data or []) if r.get("user_id")}
        except Exception:
            pass
    results: dict = {}
    for uid in sorted(ids):
        try:
            _rm, _slm, am, smm = oc.get_days(uid, days=10)
        except Exception:
            am, smm = {}, {}
        _today_league = _league_today().isoformat()
        for d in dates:
            try:
                # Yesterday's snapshot is a finished day → live=False (steps and
                # active days include that day). Today's is still being played.
                snap = hspan.compute(uid, d, am or {}, smm or {}, {}, live=(d >= _today_league))
                if snap.get("score") is not None:
                    hspan.persist_and_delta(uid, d, snap)
                results[f"{uid[:8]}@{d}"] = snap.get("score")
            except Exception as e:
                results[f"{uid[:8]}@{d}"] = f"error: {str(e)[:80]}"
    return {"users": len(ids), "dates": dates, "scores": results}


@app.post("/admin/healthspan/snapshot")
async def healthspan_snapshot(request: Request):
    """Alarm/backup for the in-process snapshot (GitHub cron drops runs;
    the loop is the real clock). Writes yesterday + today, League time."""
    _check_admin(request)
    t = _league_today()
    return _snapshot_healthspan_all([(t - timedelta(days=1)).isoformat(), t.isoformat()])


@app.post("/admin/oura/refresh")
async def oura_refresh_all(request: Request):
    """Cron (David 2026-10-09, "we are really ruining the BackNine
    experience"): pull the last 14 days from Oura for EVERY connected
    user and write the cache — on a schedule, not on app open.

    Before this, the cache was only refreshed when someone loaded the
    dashboard, and the first load of the day served yesterday while a
    background task (which could fail silently) tried to catch up. The
    Oura app showed 88/85/84 at 9:33am; BackNine showed Oct 8's 77/76/83.
    With this cron running every 20 minutes through the morning, the
    cache is already current when the user opens the app — the app just
    reads it. Tokens come from the central store; refreshes are
    persisted back so devices adopt them (single-use refresh tokens).

    Returns 207-style report; responds 500 when any connected user's
    cache is still >6h stale after the run so GitHub Actions goes red
    and David gets the email instead of finding out at 9:33am."""
    _check_admin(request)
    body = await _oura_refresh_all_users()
    if body.get("stale_after_run"):
        # Loud failure → GitHub Actions marks the run failed → email.
        raise HTTPException(status_code=500, detail=body)
    return body


async def _oura_refresh_all_users() -> dict:
    """The refresh pass itself — shared by /admin/oura/refresh and the
    in-process 20-minute timer (GitHub's scheduler dropped ~85% of runs
    over Oct 10–12, so the backend now keeps its own clock)."""
    db = get_supabase()
    if not db:
        return {"error": "db unavailable", "stale_after_run": []}
    conns: dict[str, dict] = {}
    for table in ("oura_connections", "wearable_connections"):
        try:
            q = db.table(table).select("user_id, access_token, refresh_token, expires_at")
            if table == "wearable_connections":
                q = q.eq("provider", "oura")
            for r in (q.execute().data or []):
                uid = r.get("user_id")
                if uid and r.get("access_token") and uid not in conns:
                    conns[uid] = r
        except Exception as e:
            log.error("oura refresh cron: %s read failed: %s", table, str(e)[:200])
    # Skip users who paused Oura on purpose.
    paused: set[str] = set()
    try:
        pr = db.table("profiles").select("id").not_.is_("oura_paused_at", "null").execute()
        paused = {r["id"] for r in (pr.data or [])}
    except Exception:
        pass
    now_ts = datetime.now(timezone.utc).timestamp()
    report: dict[str, str] = {}
    # Everyone on a league card of two or more — the only people the alarm is for.
    try:
        _card_players: Optional[set] = set()
        for _g in lg.active_group_ids(db):
            _card_players.update(lg.group_member_ids(db, _g))
    except Exception:
        log.exception("oura refresh: could not load league players — alarm falls back to all active users")
        _card_players = None
    stale: list[str] = []
    for uid, row in sorted(conns.items()):
        key = uid[:12]
        if uid in paused:
            report[key] = "paused"
            continue
        session = {"user_id": uid, "access_token": row["access_token"],
                   "refresh_token": row.get("refresh_token"),
                   "expires_at": int(row.get("expires_at") or 0)}
        try:
            tok, _ = await _ensure_valid_token(session)
            if not tok:
                report[key] = "no token"
                continue
            try:
                raw = await asyncio.wait_for(fetch_all(tok, days=14), timeout=45)
            except RuntimeError as re_:
                if "401" not in str(re_) and "403" not in str(re_):
                    raise
                # Stored access token rejected even though expires_at says
                # it's valid (David, Oct 9). Force a refresh with the
                # central refresh token, persist, retry once.
                rt = session.get("refresh_token")
                if not rt:
                    raise
                tokens = await oura_refresh(rt, OURA_CLIENT_ID, OURA_CLIENT_SECRET)
                fresh = {"access_token": tokens["access_token"],
                         "refresh_token": tokens.get("refresh_token", rt),
                         "expires_at": int(now_ts) + int(tokens.get("expires_in", 86400))}
                for table in ("oura_connections", "wearable_connections"):
                    try:
                        q = db.table(table).update(fresh).eq("user_id", uid)
                        if table == "wearable_connections":
                            q = q.eq("provider", "oura")
                        q.execute()
                    except Exception:
                        pass
                raw = await asyncio.wait_for(fetch_all(fresh["access_token"], days=14), timeout=45)
                report[key + " note"] = "token force-refreshed"
            r14, s14, a14, m14 = parse_oura_data(raw)
            if r14 or s14 or a14 or m14:
                # Off the event loop (2026-11-01): store_days is synchronous
                # HTTP; running it inline froze every request for the
                # duration of the write, and the dashboard "wouldn't load".
                await asyncio.to_thread(oc.store_days, uid, r14, s14, a14, m14)
                latest = max(list(r14) + list(s14) + list(a14) + list(m14))
                report[key] = f"ok through {latest}"
            else:
                report[key] = "ok (empty)"
        except HTTPException as he:
            report[key] = f"auth {he.status_code}: {str(he.detail)[:80]}"
        except Exception as e:
            report[key] = f"error: {str(e)[:120]}"
        # Alarm only for ACTIVE users (a cache write in the last 30 days)
        # whose refresh errored or left the cache >6h old. Rings in a
        # drawer (Oura returns nothing) and long-dead connections must
        # not keep the cron red forever.
        # AND only for players on a league card of two or more (2026-12-14):
        # the server's own refreshes count as "a cache write", so an account
        # nobody had opened since June stayed "active" until its Oura
        # authorization lapsed, then emailed David every hour. Stale data
        # matters when it is on a card someone reads.
        try:
            last = oc.last_fetched_at(uid)
            active = bool(last) and (datetime.now(timezone.utc) -
                datetime.fromisoformat(str(last).replace("Z", "+00:00"))).days <= 30
            if active and _card_players is not None and uid not in _card_players:
                active = False
                report[key + " note"] = "not on a league card — no alarm"
            failed = report[key].startswith(("error", "auth", "no token"))
            if active and (failed or not oc.is_fresh(uid, max_age_hours=6.0)):
                stale.append(f"{key}: {report[key]}")
        except Exception:
            pass
    body = {"ran_at": datetime.now(timezone.utc).isoformat(), "users": len(conns),
            "results": report, "stale_after_run": stale}
    log.info("oura refresh cron: %s", body)
    # Leave the reason where it can be read (2026-12-28): the alarm said only
    # "failed", and the per-user error lived in Render's logs. Written when
    # someone is stale, at most once every 30 minutes. No tokens are in here.
    if stale:
        try:
            global _OPS_STALE_LOGGED_AT
            if _time.time() - _OPS_STALE_LOGGED_AT > 1800:
                _OPS_STALE_LOGGED_AT = _time.time()
                await asyncio.to_thread(lambda: db.table("ops_events").insert(
                    {"kind": "oura_refresh_stale", "detail": body}).execute())
        except Exception:
            log.exception("ops_events write failed")
    return body


_OPS_STALE_LOGGED_AT = 0.0


_INPROC_REFRESH_MINUTES = int(os.getenv("OURA_REFRESH_MINUTES", "20"))

# App Review demo accounts (2026-10-14): synthetic Oura-shaped data with
# no real ring behind it. Rolled forward daily so the reviewer always
# sees "today", however long the review queue takes.
DEMO_USER_IDS = [u.strip() for u in os.getenv(
    "DEMO_USER_IDS",
    "26082f46-c1b5-4988-9179-274ab790f7f4,a0000000-0000-4000-8000-00000000de01",
).split(",") if u.strip()]


def _roll_demo_data_forward() -> None:
    """For each demo user, make sure yesterday and today have rows by
    copying the most recent row forward with light jitter. Idempotent."""
    db = get_supabase()
    if not db or not DEMO_USER_IDS:
        return
    import random
    from datetime import date as _d
    today = _d.today()
    for uid in DEMO_USER_IDS:
        try:
            res = (db.table("oura_daily_cache").select("*").eq("user_id", uid)
                   .order("date", desc=True).limit(1).execute())
            rows = res.data or []
            if not rows:
                continue
            latest = rows[0]
            latest_date = _d.fromisoformat(str(latest["date"])[:10])
            d = latest_date + timedelta(days=1)
            rnd = random.Random(f"{uid}:{today.isoformat()}")
            def jitter(v, lo, hi, spread):
                try:
                    return max(lo, min(hi, round(float(v) + rnd.uniform(-spread, spread))))
                except Exception:
                    return v
            while d <= today:
                rd = dict(latest.get("readiness") or {}); sl = dict(latest.get("sleep_score") or {})
                ac = dict(latest.get("activity") or {});  sm = dict(latest.get("sleep_model") or {})
                if "score" in rd: rd["score"] = jitter(rd["score"], 60, 95, 6)
                if "score" in sl: sl["score"] = jitter(sl["score"], 60, 95, 6)
                if "score" in ac: ac["score"] = jitter(ac["score"], 55, 98, 8)
                if "steps" in ac: ac["steps"] = jitter(ac["steps"], 3000, 15000, 1800)
                if "hrv" in sm and sm["hrv"] is not None: sm["hrv"] = jitter(sm["hrv"], 25, 60, 4)
                if "rhr" in sm and sm["rhr"] is not None: sm["rhr"] = jitter(sm["rhr"], 48, 66, 2)
                if "total" in sm and sm["total"]: sm["total"] = jitter(sm["total"], 5*3600, 9*3600, 1800)
                if "bedtime_start" in sm and sm["bedtime_start"]:
                    sm["bedtime_start"] = (d - timedelta(days=1)).isoformat() + str(sm["bedtime_start"])[10:]
                row = {"user_id": uid, "date": d.isoformat(), "readiness": rd, "sleep_score": sl,
                       "activity": ac if d < today else None, "sleep_model": sm,
                       "fetched_at": datetime.now(timezone.utc).isoformat()}
                db.table("oura_daily_cache").upsert(row, on_conflict="user_id,date").execute()
                latest = row
                d += timedelta(days=1)
        except Exception:
            log.exception("demo roll-forward failed for %s", uid)


def _sync_text_prompts() -> dict:
    """backend/text_prompts/*.md → public.text_prompts (2026-12-10).

    The Monday/Wednesday/Friday texts are composed by scheduled tasks whose
    prompts Claude cannot edit; every change meant David pasting three files.
    Now each task holds a three-line loader that reads its prompt from this
    table, and the table is refreshed from the repo on every deploy: edit
    the file, push, done. Only rows that changed are written."""
    from pathlib import Path
    db = get_supabase()
    folder = Path(__file__).resolve().parent / "text_prompts"
    if not db or not folder.is_dir():
        return {"synced": 0, "reason": "no db or no folder"}
    try:
        have = {r["key"]: r.get("body") for r in (db.table("text_prompts").select("key, body").execute().data or [])}
    except Exception:
        log.exception("text prompts: could not read the table")
        return {"synced": 0, "reason": "table read failed"}
    changed = []
    for f in sorted(folder.glob("*.md")):
        body = f.read_text(encoding="utf-8").strip()
        if body and have.get(f.stem) != body:
            db.table("text_prompts").upsert({
                "key": f.stem, "body": body, "updated_at": datetime.now(timezone.utc).isoformat(),
            }, on_conflict="key").execute()
            changed.append(f.stem)
    if changed:
        log.info("text prompts synced: %s", ", ".join(changed))
    return {"synced": len(changed), "keys": changed}


@app.on_event("startup")
async def _sync_text_prompts_on_startup() -> None:
    try:
        await asyncio.to_thread(_sync_text_prompts)
    except Exception:
        log.exception("text prompts: startup sync failed")


@app.on_event("startup")
async def _start_inproc_oura_refresh() -> None:
    """In-process scheduler: refresh every user's Oura cache every N
    minutes (default 20) for as long as the service is up. Set
    OURA_REFRESH_MINUTES=0 to disable (e.g. on a second instance)."""
    if _INPROC_REFRESH_MINUTES <= 0:
        return

    async def _loop():
        await asyncio.sleep(30)  # let the service finish booting
        while True:
            try:
                _roll_demo_data_forward()
            except Exception:
                log.exception("demo roll-forward failed")
            try:
                body = await _oura_refresh_all_users()
                if body.get("stale_after_run"):
                    log.error("in-process oura refresh: stale after run: %s", body["stale_after_run"])
            except Exception:
                log.exception("in-process oura refresh failed")
            # Health Span snapshot for yesterday + today (League time),
            # right after the Oura cache is fresh. Server owns the clock.
            try:
                t = _league_today()
                await asyncio.to_thread(_snapshot_healthspan_all,
                                        [(t - timedelta(days=1)).isoformat(), t.isoformat()])
            except Exception:
                log.exception("in-process healthspan snapshot failed")
            # Close the week once, Monday morning League time, after the
            # Sunday snapshot above is final: freeze the final card and
            # record the coffee.
            try:
                await asyncio.to_thread(_maybe_close_week)
            except Exception:
                log.exception("week close failed")
            try:
                await asyncio.to_thread(_write_live_standings)
            except Exception:
                log.exception("live standings write failed")
            await asyncio.sleep(_INPROC_REFRESH_MINUTES * 60)

    asyncio.create_task(_loop())


# ── Food Plan (David 2026-10-18) ─────────────────────────────────────────
import food_plan as fplan


@app.get("/api/food-plan/today")
def food_plan_today(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    prof = _get_profile(user_id) or {}
    out = fplan.today(user_id, prof, _user_local_today_iso(request))
    return out or {"plan": None}


@app.put("/api/food-plan")
async def food_plan_put(request: Request):
    """Set or update the plan. Body: partial plan dict; {"start": true}
    stamps `started` = today; {"clear": true} removes it."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    db = get_supabase()
    prof = _get_profile(user_id) or {}
    cur = (prof.get("food_plan") or {}) if isinstance(prof.get("food_plan"), dict) else {}
    if body.get("clear"):
        new_plan = None
    else:
        new_plan = {**fplan.DEFAULT_PLAN, **cur}
        for k, v in body.items():
            if k in ("start", "clear"):
                continue
            if k in fplan.DEFAULT_PLAN:
                new_plan[k] = v
        if body.get("start"):
            new_plan["started"] = _user_local_today_iso(request)
    db.table("user_profiles").upsert({"user_id": user_id, "food_plan": new_plan}, on_conflict="user_id").execute()
    return {"ok": True, "plan": new_plan}


@app.post("/api/food-plan/day")
async def food_plan_day(request: Request):
    """Taps no sensor can see: {"date", "veg_lunch", "veg_dinner", "note"}."""
    session = _require_session(request)
    body = await request.json()
    d = body.get("date") or _user_local_today_iso(request)
    ok = fplan.set_tap(session["user_id"], d, body.get("veg_lunch"), body.get("veg_dinner"), body.get("note"))
    return {"ok": ok}


WEEK_CLOSE_HOUR = 6   # Monday, League time — after Sunday's last snapshot


def _standing_row(r: dict) -> dict:
    """One player's line as stored on the frozen card and the live table."""
    return {
        "user_id": r["user_id"], "name": r["name"], "score": r.get("score"),
        "par": r.get("par"), "par_provisional": r.get("par_provisional"),
        "net": r.get("net"), "net_exact": r.get("net_exact"),
        "on_hold": r.get("on_hold", False),
        "strokes": r.get("strokes") or {},
    }


def _write_live_standings() -> dict:
    """Current week's standings → league_live_standings (2026-11-20). The
    Wednesday and Friday texts read the founding league's row; the model
    does no arithmetic. One row per league per week since 2026-12-10: every
    league with two or more players is written, founding league first, and
    one league failing never blocks another."""
    import scoreboard as scb
    import strokes as _sg
    db = get_supabase()
    if not db:
        return {}
    t = _league_today()
    _mon = t - timedelta(days=t.weekday())
    week_start = _mon.isoformat()
    out: dict = {"week_start": week_start, "leagues": {}}
    for gid in lg.active_group_ids(db):
        try:
            # The server owns the roster too: make this week's league row and
            # sync it from the league group, so Monday doesn't wait for an app open.
            _lgrow = lg._get_or_create_league(db, gid, week_start, (_mon + timedelta(days=6)).isoformat())
            ids = lg.sync_week_roster(db, gid, _lgrow["id"]) if _lgrow.get("id") else []
            if not ids:
                continue
            built = scb.build(today=t, ids=ids, live=True)
            rows = [_standing_row(r) for r in built["rows"]]
            db.table("league_live_standings").upsert({
                "week_start": week_start, "league_id": gid, "as_of": t.isoformat(), "standings": rows,
                "rule": _sg.RULE_TEXT, "updated_at": datetime.now(timezone.utc).isoformat(),
            }, on_conflict="week_start,league_id").execute()
            out["leagues"][gid] = len(rows)
        except Exception:
            log.exception("live standings failed for league %s", gid)
    out["players"] = out["leagues"].get(lg.FOUNDING_LEAGUE, 0)
    return out


_CLOSE_RETRY_AT: dict = {}


def _leagues_with_week(db, week_start: str) -> list[int]:
    """League ids that have a card for the week starting `week_start`."""
    # Only leagues with two or more players on that week's card: a solo
    # league has no coffee to settle and would be recomputed all Monday.
    ids: list[int] = []
    try:
        res = db.table("leagues").select("id, tier").eq("week_start", week_start).execute()
        for r in (res.data or []):
            gid = int(r["tier"])
            if gid == lg.FOUNDING_LEAGUE:
                continue
            n = db.table("league_members").select("user_id").eq("league_id", r["id"]).execute()
            if len(n.data or []) >= 2:
                ids.append(gid)
    except Exception:
        log.exception("leagues_with_week failed for %s", week_start)
    return [lg.FOUNDING_LEAGUE] + sorted(set(ids))


def _close_week(sunday: date, force: bool = False) -> dict:
    """Close every league's week ending `sunday`. Returns the founding
    league's result (the shape the Monday backup job reads) with the other
    leagues under "others". One league failing never blocks another."""
    db = get_supabase()
    if not db:
        return {"closed": False, "reason": "db unavailable"}
    week_start = (sunday - timedelta(days=6)).isoformat()
    main: dict = {}
    others: dict = {}
    for gid in _leagues_with_week(db, week_start):
        # A league that could not close (too few scored players) is not
        # recomputed every 20 minutes all Monday: try again in three hours.
        _ck = (gid, week_start)
        if not force and _time.time() - _CLOSE_RETRY_AT.get(_ck, 0) < 3 * 3600:
            continue
        try:
            res = _close_league_week(sunday, gid, force=force)
            if not res.get("closed") and res.get("reason") != "already closed":
                _CLOSE_RETRY_AT[_ck] = _time.time()
        except Exception as exc:
            log.exception("week close failed for league %s", gid)
            res = {"closed": False, "reason": f"error: {type(exc).__name__}", "week_start": week_start}
        if gid == lg.FOUNDING_LEAGUE:
            main = res
        else:
            others[gid] = {k: v for k, v in res.items() if k != "final"}
    main = main or {"closed": False, "reason": "no founding league card", "week_start": week_start}
    if others:
        main["others"] = others
    return main


def _close_league_week(sunday: date, league_id: int = 1, force: bool = False) -> dict:
    """Freeze ONE league's final card for the week ending `sunday`: standings as
    of Sunday (full seven days), coffee loser/winner, closed_at.
    Idempotent — a closed week is never re-closed unless forced."""
    import scoreboard as scb
    db = get_supabase()
    if not db:
        return {"closed": False, "reason": "db unavailable"}
    week_start = (sunday - timedelta(days=6)).isoformat()
    try:
        ex = (db.table("coffee_ledger").select("closed_at").eq("week_start", week_start)
                .eq("league_id", league_id).limit(1).execute())
        if ex.data and ex.data[0].get("closed_at") and not force:
            return {"closed": False, "reason": "already closed", "week_start": week_start}
    except Exception:
        pass
    ids = scb.league_member_ids(db, week_start, tier=league_id)   # that week's field
    if not ids:
        if league_id != lg.FOUNDING_LEAGUE:
            return {"closed": False, "reason": "no players", "week_start": week_start}
        ids = None                                              # founding league: env whitelist as fallback
    built = scb.build(today=sunday, ids=ids, live=False)
    rows = built["rows"]
    scored = [r for r in rows if r.get("net") is not None and not r.get("on_hold")]
    if len(scored) < 2:
        return {"closed": False, "reason": "fewer than 2 scored players", "week_start": week_start}
    winner, loser = scored[0], scored[-1]
    final = [_standing_row(r) | {
        "bands": {k: {"points": v.get("points"), "max": v.get("max"), "value": v.get("value"), "label": v.get("label")}
                  for k, v in (r.get("_components") or {}).items()},
    } for r in rows]
    db.table("coffee_ledger").upsert({
        "week_start": week_start, "league_id": league_id,
        "loser_user_id": loser["user_id"], "winner_user_id": winner["user_id"],
        "loser_score": loser["net"], "winner_score": winner["net"],
        "final_standings": final,
        "closed_at": datetime.now(timezone.utc).isoformat(),
    }, on_conflict="week_start,league_id").execute()
    log.info("week closed: league %s %s loser=%s winner=%s", league_id, week_start, loser["name"], winner["name"])
    return {"closed": True, "week_start": week_start, "loser": loser["name"], "winner": winner["name"], "final": final}


def _maybe_close_week() -> None:
    """Called from the 20-min loop. On Monday at/after WEEK_CLOSE_HOUR
    (League time) close the week that ended yesterday, once."""
    from zoneinfo import ZoneInfo
    now = datetime.now(tz=ZoneInfo(LEAGUE_TZ))
    if now.weekday() != 0 or now.hour < WEEK_CLOSE_HOUR:
        return
    res = _close_week(now.date() - timedelta(days=1))
    if res.get("closed"):
        log.info("week close: %s", res)


@app.post("/admin/coffee/record")
async def coffee_record(request: Request, week_end: Optional[str] = None, force: bool = False):
    """Close a week (default: the most recent Sunday, League time) —
    freeze the final card + coffee. The loop does this on its own
    Monday morning; this endpoint is the manual/backup path."""
    _check_admin(request)
    if week_end:
        sunday = date.fromisoformat(week_end)
    else:
        t = _league_today()
        sunday = t - timedelta(days=(t.weekday() + 1) % 7)   # most recent Sunday (today if Sunday)
    return _close_week(sunday, force=force)


@app.get("/api/leagues/final")
def get_final_card(request: Request, w: Optional[str] = None, league: Optional[int] = None):
    """The frozen final card for the week starting `w` (Monday). The
    Monday text links here; without this the link landed on a fresh,
    empty week (David 2026-10-31)."""
    session = _require_session(request)
    me = session["user_id"]
    db = get_supabase()
    if not db:
        return {"week_start": w, "standings": None}
    try:
        _my_league = league if (league is not None and lg.is_member(db, me, league)) else lg.default_league(db, me)
        if _my_league is None:
            return {"week_start": w, "standings": None}
        q = (db.table("coffee_ledger").select("week_start, final_standings, closed_at, loser_user_id, winner_user_id, settled_at")
               .eq("league_id", _my_league))
        q = q.eq("week_start", w) if w else q.order("week_start", desc=True)
        res = q.limit(1).execute()
    except Exception:
        return {"week_start": w, "standings": None}
    row = (res.data or [None])[0]
    if not row or not row.get("final_standings"):
        return {"week_start": w, "standings": None}
    standings = [{**r, "is_me": r.get("user_id") == me} for r in row["final_standings"]]
    return {
        "week_start": str(row["week_start"]), "closed_at": row.get("closed_at"),
        "standings": standings, "loser_user_id": row.get("loser_user_id"),
        "winner_user_id": row.get("winner_user_id"), "settled": bool(row.get("settled_at")),
    }


@app.post("/admin/scoreboard/send")
async def scoreboard_send(request: Request):
    _check_admin(request)
    import scoreboard as scb
    built = scb.build()
    if not built["rows"]:
        raise HTTPException(status_code=400, detail="SCOREBOARD_RECIPIENTS is empty")
    result = await scb.send(built["text"])
    return {"week_label": built["week_label"], **result}


@app.delete("/admin/oura/webhook-subscriptions/{subscription_id}")
async def delete_oura_webhook_subscription(subscription_id: str, request: Request):
    """Delete a specific Oura webhook subscription (useful for re-registering)."""
    _check_admin(request)

    import httpx

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.delete(
            f"https://api.ouraring.com/v2/webhook/subscription/{subscription_id}",
            headers={
                "x-client-id":     OURA_CLIENT_ID,
                "x-client-secret": OURA_CLIENT_SECRET,
            },
        )
        return {"status": r.status_code}


# ── Dashboard ─────────────────────────────────────────────────────────────────

def _empty_dashboard_payload(session: dict) -> dict:
    """Complete dashboard shape with empty/null values, for authenticated users
    who haven't connected Oura. Every key the frontend destructures is present
    so the dashboard renders its empty states rather than throwing on a missing
    `today` / `coaches` / `trend`.

    Includes `has_apple_health` + `apple_health` keys so the frontend can render
    Apple Health metrics for non-Oura users when they're syncing via the iOS
    Shortcut. The dashboard endpoint overlays real AH data into these keys when
    present; defaults here keep them safely null.
    """
    _empty_coach = {"color": "#111827", "border": "#d1d5db", "icon": "", "title": "", "msg": ""}
    return {
        "generated":         datetime.now(timezone.utc).isoformat(),
        "data_through":      None,
        "provider":          session.get("provider", "supabase"),
        "has_oura":          False,
        "has_apple_health":  False,
        "apple_health":      None,
        "today": {
            "date":               None,
            "calendar_today":     None,
            "readiness":          {},
            "sleep":              {},
            "activity":           {},
            "yesterday_activity": {},
            "activity_live":      None,
            "today_activity":     {},
            "sleep_model":        {},
        },
        "training_load": {
            "acwr": None, "acute_avg": None, "chronic_avg": None,
            "zone": "unknown", "label": "Not enough data", "color": "#6b7280",
            "acute_days": 7, "chronic_days": 28,
        },
        "readiness_forecast": {
            "score": 0, "label": "—", "color": "#6b7280",
            "hrv_adj": 0, "sleep_adj": 0, "base": 0,
        },
        "prediction_accuracy": None,
        "longevity_score":     {"score": None, "grade": None, "components": {}},
        "weekly_healthspan":   {"score": None, "grade": "No data", "components": {},
                                "bands_present": 0, "max_possible": 0, "caveat": ""},
        "biological_age":      {
            "biological_age": None, "chronological_age": None,
            "delta_years": None, "confidence": "low", "n_markers": 0,
            "components": [], "caveat": "",
        },
        "trend":    [],
        "coaches":  {"overall": _empty_coach, "sleep": _empty_coach, "activity": _empty_coach},
        "coaching": {"short": [], "mid": [], "long": [], "meta": {}},
    }


def _diff_new_safe_tags(user_id: str, raw_tags: list[dict]) -> list[dict]:
    """Return only the SAFE-allowed tags from `raw_tags` that aren't yet
    stored in oura_tags for this user. Lets us emit one friend_event
    per genuinely-new tag instead of spamming on every cache refresh."""
    safe_in_batch = [t for t in (raw_tags or [])
                     if t.get("tag_type_code") in otags.SAFE_TAGS and t.get("id")]
    if not safe_in_batch:
        return []
    try:
        sb = get_supabase()
        if not sb:
            return []
        existing = (
            sb.table("oura_tags")
              .select("external_id")
              .eq("user_id", user_id)
              .in_("external_id", [t["id"] for t in safe_in_batch])
              .execute()
        )
        already = {r["external_id"] for r in (existing.data or [])}
        return [t for t in safe_in_batch if t["id"] not in already]
    except Exception:
        return []


def _emit_tag_friend_events(user_id: str, new_safe_tags: list[dict]) -> None:
    """Post each genuinely-new SAFE tag into the PulseFeed as a
    friend_event. Private tags (alcohol, intimacy, medication, period,
    pain) never reach this function — the SAFE_TAGS allow-list in
    oura_tags.py is the privacy gate. Best-effort; never blocks anything."""
    if not new_safe_tags:
        return
    profile  = _get_profile(user_id) or {}
    name     = (profile.get("name") or "").strip() or "Friend"
    for t in new_safe_tags:
        try:
            info = otags.describe(t.get("tag_type_code") or "")
            frd.record_event(
                user_id    = user_id,
                event_type = "tag_logged",
                payload    = {
                    "tag_code":  t.get("tag_type_code"),
                    "tag_label": info.get("label"),
                    "tag_emoji": info.get("emoji"),
                    "day":       t.get("start_day"),
                    "comment":   (t.get("comment") or "")[:140],
                },
                user_name  = name,
            )
        except Exception:
            continue


async def _import_oura_events_bg(user_id: str, access_token: str) -> None:
    """Import Oura workouts/sessions/naps/tags off the request path.

    Runs on every dashboard load (idempotent inserts — unique index on
    (user_id, source, external_id); tag storage dedupes on tag id).
    Extracted 2026-09-02 from the dashboard's cache-miss branch, where
    it silently stopped running once the cache got reliable — David's
    "workouts stopped importing July 6" mystery. Best-effort: any
    failure is swallowed; the next load retries.
    """
    try:
        _ow = await oura_fetch_workouts(access_token, days=30)
        _os = await oura_fetch_sessions(access_token, days=30)
        _on = await oura_fetch_naps(access_token, days=30)
        _on_norm = [{
            "id":             f"nap_{n.get('id')}",
            "type":           "nap",
            "day":            n.get("day"),
            "start_datetime": n.get("bedtime_start"),
            "end_datetime":   n.get("bedtime_end"),
        } for n in (_on or []) if n.get("id") and n.get("day")]
        if _ow or _os or _on_norm:
            trn.import_oura_events(user_id, _ow, (_os or []) + _on_norm)
    except Exception:
        log.exception("oura events import failed for %s", user_id)
    try:
        _ot = await oura_fetch_tags(access_token, days=60)
        if _ot:
            _new_safe_tags = _diff_new_safe_tags(user_id, _ot)
            otags.store_tags(user_id, _ot)
            if _new_safe_tags:
                _emit_tag_friend_events(user_id, _new_safe_tags)
    except Exception:
        log.exception("oura tags import failed for %s", user_id)


async def _refresh_oura_cache_bg(user_id: str, access_token: str, days: int) -> None:
    """Background-task: refresh Oura day summaries + import workouts.

    Used by the dashboard endpoint's stale-while-revalidate path: when we have
    cache that's recent-enough to serve immediately (<2h) we return it and
    spawn this to update the cache for the *next* request. Best-effort — any
    error is swallowed; the next dashboard hit will retry the live fetch
    inline if the cache is still stale.
    """
    try:
        # Recent window FIRST (David 2026-09-22, "Oura and BackNine are
        # way off this morning"): the single 365-day pull is the one
        # Oura's readiness endpoint is known to choke on, and when it
        # failed, TODAY's provisional scores never got updated — the
        # dashboard sat on the 8:54am snapshot all day while the Oura app
        # moved on. A 14-day pull is fast and reliable; do it first so
        # today is always current, then attempt the deep history.
        try:
            raw14 = await fetch_all(access_token, days=14)
            r14, s14, a14, m14 = parse_oura_data(raw14)
            if r14 or s14 or a14 or m14:
                await asyncio.to_thread(oc.store_days, user_id, r14, s14, a14, m14)
        except Exception as _e:
            # Oct 9: David's cache sat untouched for 24h+ (last write Oct 8
            # 14:04 UTC) while the dashboard served it as "fresh". This
            # path swallowed WHY. Log the actual error every time.
            log.error("bg oura refresh: 14-day pass failed for %s: %s", user_id, str(_e)[:300])
        if days > 14:
            raw = await fetch_all(access_token, days=days)
            live_rm, live_slm, live_am, live_smm = parse_oura_data(raw)
            if live_rm or live_slm or live_am or live_smm:
                try:
                    await asyncio.to_thread(oc.store_days, user_id, live_rm, live_slm, live_am, live_smm)
                except Exception:
                    pass
        try:
            _ow = await oura_fetch_workouts(access_token, days=30)
            _os = await oura_fetch_sessions(access_token, days=30)
            _on = await oura_fetch_naps(access_token, days=30)
            # Normalize naps (from sleep endpoint) into the session shape
            # import_oura_events expects: bedtime_start/end → start/end_datetime.
            # Naps then flow through the same import path as sessions and
            # become training_workouts rows with kind='session' and 🛌 emoji.
            _on_norm = [{
                "id":             f"nap_{n.get('id')}",
                "type":           "nap",
                "day":            n.get("day"),
                "start_datetime": n.get("bedtime_start"),
                "end_datetime":   n.get("bedtime_end"),
            } for n in (_on or []) if n.get("id") and n.get("day")]
            if _ow or _os or _on_norm:
                trn.import_oura_events(user_id, _ow, (_os or []) + _on_norm)
        except Exception:
            pass
        try:
            _ot = await oura_fetch_tags(access_token, days=60)
            if _ot:
                # Identify newly-stored SAFE tags so we can emit one
                # friend_event per. We diff against existing external_ids
                # before the upsert to avoid spamming the feed on every
                # cache refresh.
                _new_safe_tags = _diff_new_safe_tags(user_id, _ot)
                otags.store_tags(user_id, _ot)
                if _new_safe_tags:
                    _emit_tag_friend_events(user_id, _new_safe_tags)
        except Exception:
            pass
    except Exception:
        # Auth errors, 5xx from Oura — drop silently. The inline path will
        # surface them next time the cache truly goes cold.
        pass



def _ah_last_synced_at(user_id: str) -> Optional[str]:
    """Most recent apple_health_daily write for the user — the honest
    freshness stamp for Apple Watch users (their data is pushed by the
    phone, not pulled by us, so 'when' matters)."""
    try:
        db = get_supabase()
        res = (db.table("apple_health_daily").select("updated_at").eq("user_id", user_id)
                 .order("updated_at", desc=True).limit(1).execute())
        rows = res.data or []
        return rows[0]["updated_at"] if rows else None
    except Exception:
        return None


async def _force_refresh_oura_token(user_id: str, session: dict) -> Optional[str]:
    """Oura rejected an access token our expires_at still considers valid.

    First: is this simply a device holding yesterday's tokens? If the central
    store has a DIFFERENT access token, return that one — no refresh at all.
    Otherwise refresh with the central store's refresh token and persist.
    A session's own refresh token is presented only when the central store
    has no row for this user (2026-12-28 — see _ensure_valid_token)."""
    db = get_supabase()
    central: Optional[dict] = None
    try:
        for table in ("oura_connections", "wearable_connections"):
            q = db.table(table).select("access_token, refresh_token, expires_at").eq("user_id", user_id)
            if table == "wearable_connections":
                q = q.eq("provider", "oura")
            rows = (q.limit(1).execute()).data or []
            if rows and rows[0].get("access_token"):
                central = rows[0]
                break
    except Exception:
        pass
    now_ts = datetime.now(timezone.utc).timestamp()
    if central and central["access_token"] != session.get("access_token"):
        try:
            c_exp = int(float(central.get("expires_at") or 0))
        except (TypeError, ValueError):
            c_exp = 0
        if c_exp and now_ts <= c_exp - 60:
            log.info("oura: stale device session for %s — adopted central tokens, no refresh", user_id[:12])
            return central["access_token"]
    rt = (central or {}).get("refresh_token") or (None if central else session.get("refresh_token"))
    if not rt:
        return None
    try:
        tokens = await oura_refresh(rt, OURA_CLIENT_ID, OURA_CLIENT_SECRET)
    except Exception as exc:
        log.warning("oura force-refresh failed for %s: %s", user_id[:12], str(exc)[:160])
        return None
    fresh = {"access_token": tokens["access_token"],
             "refresh_token": tokens.get("refresh_token", rt),
             "expires_at": int(now_ts) + int(tokens.get("expires_in", 86400))}
    for table in ("oura_connections", "wearable_connections"):
        try:
            q = db.table(table).update(fresh).eq("user_id", user_id)
            if table == "wearable_connections":
                q = q.eq("provider", "oura")
            q.execute()
        except Exception:
            pass
    log.warning("oura token force-refreshed for %s (dashboard 401)", user_id)
    return fresh["access_token"]

class _Tick:
    """Phase timer for the dashboard (2026-11-03): where do 5.5 s go?"""
    def __init__(self):
        import time as _t
        self._t = _t
        self.t0 = _t.perf_counter(); self.last = self.t0; self.rows = []
    def tick(self, label):
        now = self._t.perf_counter()
        self.rows.append((label, round((now - self.last) * 1000)))
        self.last = now
    def total_ms(self):
        return round((self._t.perf_counter() - self.t0) * 1000)
    def report(self):
        top = sorted(self.rows, key=lambda r: -r[1])[:12]
        return {"total_ms": self.total_ms(), "phases": [{"before": a, "ms": m} for a, m in top]}


@app.get("/api/dashboard")
async def get_dashboard(request: Request, background_tasks: BackgroundTasks, days: int = 365):
    session = _require_session(request)
    user_id = session["user_id"]
    _tt = _Tick()   # phase timings → payload["_timing"] with ?debug_timing=1 (2026-11-03)

    # ── Resolve Oura access token ─────────────────────────────────────────────
    # Supabase-auth users may not have Oura in their session cookie — look it
    # up from wearable_connections first, then fall back to oura_connections.
    #
    # Why two tables: wearable_connections.user_id is UUID (works for
    # Supabase-native users), oura_connections.user_id is text (works for
    # legacy Oura-only accounts like David's `oura_6c-...`). Text ids
    # can never match wearable_connections' UUID column so we would
    # miss them without the fallback. David 2026-08-06 — this was why
    # the dashboard showed "Connect a tracker" for a fully-connected
    # Oura user with 341 days of cached data.
    if not session.get("access_token"):
        db = get_supabase()
        if db:
            try:
                res = (
                    db.table("wearable_connections")
                    .select("access_token, refresh_token, expires_at")
                    .eq("user_id", user_id)
                    .eq("provider", "oura")
                    .execute()
                )
                rows = res.data or []
                if rows:
                    session = {**session, **rows[0]}
            except Exception:
                pass
        # Fall back to oura_connections for text-typed user_ids
        if db and not session.get("access_token"):
            try:
                res2 = (
                    db.table("oura_connections")
                    .select("access_token, refresh_token, expires_at")
                    .eq("user_id", user_id)
                    .limit(1)
                    .execute()
                )
                rows2 = res2.data or []
                if rows2:
                    session = {**session, **rows2[0]}
            except Exception:
                pass

    if session.get("access_token"):
        # Import Oura events (workouts, naps, tags) in the background on
        # EVERY load — cheap, idempotent, and no longer tied to cache
        # misses (see _import_oura_events_bg).
        background_tasks.add_task(
            _import_oura_events_bg, user_id, session["access_token"]
        )

    # Oura-by-evidence (David 2026-09-30): on Sep 30 at 7:45am the iOS app
    # rendered BackNine-estimated rings (57/62) for David — a user with a
    # year of Oura data and valid tokens in oura_connections — meaning the
    # token lookup above came back empty on that load (transient DB blip,
    # RLS hiccup, whatever). Falling into the Apple-Health-only path for
    # an Oura user is the worst outcome: wrong numbers with no error.
    # Rule: if the Oura cache has recent data, this IS an Oura user; run
    # the Oura path from cache even without a token (the inline fetch
    # will fail closed and serve cache, exactly like an Oura outage).
    _has_oura_cache = False
    if not session.get("access_token"):
        try:
            _c_rm, _c_slm, _c_am, _c_smm = oc.get_days(user_id, days=8)
            _has_oura_cache = bool(_c_rm or _c_slm or _c_smm)
        except Exception:
            _has_oura_cache = False
        if _has_oura_cache:
            log.warning("dashboard: no Oura token resolved for %s but Oura cache exists — serving Oura path from cache", user_id)

    if not session.get("access_token") and not _has_oura_cache:
        # User is authenticated but hasn't connected Oura yet. Build the empty
        # payload baseline, then overlay Apple Health data if they're syncing it.
        # Without this, non-Oura users (e.g. email signups using Health Auto
        # Export) saw a totally blank dashboard even though their HealthKit
        # numbers were landing in the DB.
        payload = _empty_dashboard_payload(session)
        try:
            ah_sum = ah.get_summary(user_id, days=30)
        except Exception:
            ah_sum = {"has_data": False}
        if ah_sum.get("has_data"):
            payload["has_apple_health"] = True
            payload["data_through"]     = ah_sum.get("as_of")
            payload["apple_health"]     = {
                "as_of":   ah_sum.get("as_of"),
                "today":   ah_sum.get("today") or {},
                "averages": ah_sum.get("averages") or {},
                "days_synced": ah_sum.get("days_synced"),
            }
            # Last-sync time helps users trust the freshness of these numbers.
            try:
                db_sb = get_supabase()
                if db_sb:
                    last_res = (
                        db_sb.table("apple_health_daily")
                        .select("updated_at")
                        .eq("user_id", user_id)
                        .order("updated_at", desc=True)
                        .limit(1)
                        .execute()
                    )
                    if last_res.data:
                        payload["apple_health"]["last_sync_at"] = last_res.data[0].get("updated_at")
            except Exception:
                pass

        # ── Scores for non-Oura users (David 2026-09-10) ─────────────
        # "Why does Chris not have a longevity score when Apple is
        # connected?" Because this early-return branch skipped ALL
        # score computation — AH-only users got raw sleep/steps but
        # never Bio Age, Health Span, or QYL, regardless of data
        # quality. Every AH fallback we built (healthspan #190,
        # bioage labs) sat in code this path never called. Compute
        # the same stack here from Apple Health + labs + BP log.
        _today_ah   = _user_local_today_iso(request)
        _profile_ah = _get_profile(user_id)
        try:
            _rows_ah = sorted(
                (ah.get_data(user_id, days=14) or []),
                key=lambda r: str(r.get("date") or ""), reverse=True,
            )

            def _ah_latest(field: str):
                for r in _rows_ah:
                    if r.get(field) is not None:
                        return float(r[field])
                return None

            def _ah_avg(field: str, n: int = 7):
                vals = [float(r[field]) for r in _rows_ah[:n] if r.get(field) is not None]
                return (sum(vals) / len(vals)) if vals else None

            _bp_sys_ah = None
            try:
                _bp_rows_ah = bp.list_readings(user_id, days=7)
                _sys_vals_ah = [r["systolic"] for r in _bp_rows_ah if r.get("systolic") is not None]
                if _sys_vals_ah:
                    _bp_sys_ah = round(sum(_sys_vals_ah) / len(_sys_vals_ah))
            except Exception:
                pass

            _bio_metrics_ah = {
                "hrv":                     _ah_avg("hrv"),
                "rhr":                     _ah_avg("resting_hr"),
                "vo2_max":                 _ah_latest("vo2_max") or (_profile_ah or {}).get("vo2_max"),
                "body_fat_percentage":     _ah_latest("body_fat_percentage"),
                "sleep_hours":             _ah_avg("sleep_hours"),
                "blood_pressure_systolic": _bp_sys_ah,
            }
            _bio_ah = bioage.compute(_bio_metrics_ah, _profile_ah or {},
                                     labs=bioage.latest_labs(user_id))
            try:
                _bio_ah["trend"] = bioage.persist_and_delta(user_id, _today_ah, _bio_ah)
            except Exception:
                _bio_ah["trend"] = None
            payload["biological_age"] = _bio_ah
        except Exception:
            log.exception("AH-only bio age failed for %s", user_id)

        try:
            _caps_ah = (_profile_ah.get("enabled_capabilities") or []) if _profile_ah else []
            _hs_ah = hspan.compute(user_id, _today_ah, {}, {}, _profile_ah or {},
                                   capabilities=_caps_ah)
            try:
                _hs_ah["trend"] = hspan.persist_and_delta(user_id, _today_ah, _hs_ah)
            except Exception:
                _hs_ah["trend"] = None
            payload["weekly_healthspan"] = _hs_ah
        except Exception:
            log.exception("AH-only healthspan failed for %s", user_id)

        try:
            if payload.get("biological_age"):
                payload["biological_age"]["projection"] = bioage.project(
                    payload["biological_age"],
                    (payload.get("weekly_healthspan") or {}).get("score"),
                )
        except Exception:
            pass

        # ── BackNine-computed rings (David 2026-09-10) ───────────────
        # AH users had scores but no rings — Oura's Readiness/Sleep/
        # Activity are proprietary, so we compute our own transparent
        # equivalents (see apple_health.estimate_ring_scores). Same
        # payload slots the Oura path fills, plus estimated=True so the
        # UI can badge them as BackNine-computed.
        try:
            if _rows_ah:
                _ring = ah.estimate_ring_scores(_rows_ah)
                payload["today"].update({
                    "date":           _ring.get("date"),
                    "calendar_today": _today_ah,
                    "readiness":      _ring.get("readiness") or {},
                    "sleep":          _ring.get("sleep") or {},
                    "activity":       _ring.get("activity") or {},
                    "estimated":      True,
                })
                # Per-day trend (ascending) so ring fallbacks + charts work.
                _trend_ah = []
                for _i in range(min(len(_rows_ah), 14) - 1, -1, -1):
                    _r = ah.estimate_ring_scores(_rows_ah[_i:])
                    _trend_ah.append({
                        "date":      _r.get("date"),
                        "readiness": (_r.get("readiness") or {}).get("score"),
                        "sleep":     (_r.get("sleep") or {}).get("score"),
                        "activity":  (_r.get("activity") or {}).get("score"),
                    })
                payload["trend"] = _trend_ah
        except Exception:
            log.exception("AH ring estimation failed for %s", user_id)

        _attach_provisional_qyl(payload, user_id)
        return payload

    access_token, refreshed_session = await _ensure_valid_token(session)
    if refreshed_session:
        session = refreshed_session

    _tt.tick("Load cache as a baseline then refresh li")
    # ── Load cache as a baseline, then refresh live if stale ──────────────────
    # We ALWAYS read the cache first so it can serve as a fallback. A live fetch
    # only *replaces* the cache when it returns real data — a transient empty or
    # sparse Oura response must never blank the dashboard or overwrite good
    # cached data. (That was the cause of "my Oura data vanished mid-day": a
    # stale cache + an empty live fetch wiped the rings and corrupted the cache,
    # while the morning's cached briefing kept showing the real numbers.)
    rm, slm, am, smm = {}, {}, {}, {}
    oura_vo2_max: float | None = None
    try:
        rm, slm, am, smm = await asyncio.to_thread(oc.get_days, user_id, days)   # off the loop (365 rows)
    except Exception:
        pass
    have_cache = bool(rm or slm or am or smm)

    fresh = False
    try:
        fresh = oc.is_fresh(user_id, max_age_hours=0.5)
    except Exception:
        pass
    # Only trust the cache if it's both fresh AND actually has data — a fresh but
    # empty cache row should still trigger a live fetch.
    cache_hit = fresh and have_cache
    # Oct 12 (David): Oura revises provisional scores through the morning,
    # and a 20-min cron snapshot can lag the Oura app by a revision. Serve
    # the cache instantly, but if it's more than 3 minutes old, refresh in
    # the background and flag it so the client re-pulls once in ~15s. Gap
    # goes from "up to 20 minutes" to "a few seconds", no spinner.
    bg_refreshing = False
    if cache_hit:
        try:
            if not oc.is_fresh(user_id, max_age_hours=0.05) and access_token:
                background_tasks.add_task(_refresh_oura_cache_bg, user_id, access_token, 14)
                bg_refreshing = True
        except Exception:
            pass

    # Even when the cache is fresh, bypass it if today's session detail is
    # missing — Oura processes scores quickly but session detail takes longer.
    # Re-fetching live catches the moment Oura finishes processing.
    # `force_live` (David 2026-09-22): this bypass used to set cache_hit
    # False and then get silently OVERRIDDEN by the 24h stale-while-
    # revalidate block below, which flipped cache_hit back to True. Net
    # effect: on any morning where the score landed before the session
    # detail, the dashboard served the provisional snapshot all day and
    # only the (fragile, 365-day) background refresh could fix it. Now
    # the bypass skips SWR and runs the fast 14-day inline fetch.
    force_live = False
    today_str_check = _user_local_today_iso(request)
    if have_cache and slm.get(today_str_check) and not smm.get(today_str_check):
        cache_hit = False
        force_live = True  # today's score is in, session detail isn't — go get it
    # First open of the day (David 2026-10-09): the cache had NO row for
    # today at 9:33am while the Oura app already showed 88/85/84. SWR
    # served yesterday and refreshed in the background — so the first
    # open of every morning was a day behind, and only the second open
    # was right. If there's no row for the user's local today, fetch live
    # inline. Throttled by the 30-min freshness check so we don't hit
    # Oura on every load while they genuinely haven't published yet.
    if have_cache and not force_live and not slm.get(today_str_check) and not rm.get(today_str_check):
        try:
            if not oc.is_fresh(user_id, max_age_hours=0.5):
                cache_hit = False
                force_live = True
        except Exception:
            pass

    _tt.tick("Stalewhilerevalidate")
    # ── Stale-while-revalidate ─────────────────────────────────────────────────
    # If we missed the strict 30-min freshness window but the cache is still
    # under 2 hours old, serve cache immediately and refresh Oura in the
    # background. This kills the "spins a little and loads health data" wait
    # that users hit on every page visit — Oura's API adds ~2-4 sec to every
    # cold dashboard load, even when our cache is only 45 minutes stale.
    # Background refresh is best-effort; the next dashboard hit either reads
    # the freshly-updated cache, or (if the background task failed) falls
    # through to the inline live fetch below.
    if not cache_hit and have_cache and not force_live:
        swr_ok = False
        try:
            # 24h window (was 2h — David 2026-09-01): the 2h cliff meant
            # every FIRST open of the day missed SWR and fell into the
            # slow inline live fetch below. With Oura's API degraded
            # (readiness/workouts endpoints failing), that fetch could
            # hang for minutes while the app showed him as a non-Oura
            # user. Yesterday's data NOW + background refresh beats
            # perfect data after a multi-minute spinner, every time.
            swr_ok = oc.is_fresh(user_id, max_age_hours=24.0)
        except Exception:
            pass
        if swr_ok:
            cache_hit = True
            bg_refreshing = True
            background_tasks.add_task(
                _refresh_oura_cache_bg, user_id, access_token, days
            )

    if not cache_hit:
        try:
            # Inline fetch pulls a SMALL window (14d) — the user is
            # waiting on this request, and the interactive dashboard
            # only renders recent data. The full-history refresh (365d)
            # runs as a background task below. Before this (2026-09-01),
            # a cold cache meant six 365-day Oura calls inline; with
            # Oura's API degraded that was a multi-minute spinner while
            # the app claimed the user had no Oura at all.
            # Cap the wait when we have a cache to fall back on — a slow
            # Oura morning should cost ~12s at worst, never a hung spinner.
            try:
                if have_cache:
                    raw = await asyncio.wait_for(fetch_all(access_token, days=min(days, 14)), timeout=12)
                else:
                    raw = await fetch_all(access_token, days=min(days, 14))
            except RuntimeError as _re:
                if not ("401" in str(_re) or "403" in str(_re)):
                    raise
                # Stored access token rejected though not yet "expired" —
                # the multi-device token war. Force a refresh with the
                # central refresh token, persist, retry once (same as the
                # cron). Before this, the dashboard quietly served cache
                # forever and only the user re-connecting fixed it.
                _ft = await _force_refresh_oura_token(user_id, session)
                if not _ft:
                    raise
                access_token = _ft
                raw = await asyncio.wait_for(fetch_all(access_token, days=min(days, 14)), timeout=12)
            live_rm, live_slm, live_am, live_smm = parse_oura_data(raw)
            # Only adopt live data when it actually came back with something;
            # otherwise keep whatever the cache gave us above. MERGE the
            # 14-day live window over the cached history (don't replace —
            # that would wipe a year of trend data from this request).
            if live_rm or live_slm or live_am or live_smm:
                rm  = {**rm,  **live_rm}
                slm = {**slm, **live_slm}
                am  = {**am,  **live_am}
                smm = {**smm, **live_smm}
                try:
                    import baseline as _bl
                    smm = _bl.apply_discontinuity(smm, oc.reset_date_for(user_id))
                except Exception:
                    pass
                oura_vo2_max = parse_oura_vo2_max(raw)
                # Upsert only the freshly-fetched days into the cache.
                try:
                    await asyncio.to_thread(oc.store_days, user_id, live_rm, live_slm, live_am, live_smm)
                except Exception:
                    pass
                # Deep history refresh happens off the request path.
                try:
                    background_tasks.add_task(
                        _refresh_oura_cache_bg, user_id, access_token, days
                    )
                except Exception:
                    pass

            # Workouts/sessions/naps/tags import moved to
            # _import_oura_events_bg, scheduled on EVERY dashboard load
            # below (2026-09-02). Living only in this cache-miss branch
            # was why workout imports "stalled after July 6" — once the
            # cache started hitting reliably, this code simply never ran
            # again. The Oura API was fine the whole time.
        except Exception as exc:
            exc_str = str(exc).lower()
            if "401" in exc_str or "403" in exc_str or "token" in exc_str or "expired" in exc_str:
                # Genuine auth failure with no cached data → prompt reconnect.
                # If we DO have cache, fall through and serve it rather than
                # blocking the whole dashboard on a transient auth blip.
                if not have_cache:
                    raise HTTPException(
                        status_code=401,
                        detail="Oura token expired — please reconnect your Oura Ring.",
                    )
            elif not (rm or slm or am or smm):
                raise HTTPException(status_code=502, detail=f"Oura API error: {exc}")

    _tt.tick("Today  anchor to the most recent availab")
    # ── "Today" — anchor to the most recent available data ───────────────────
    # Oura sleep scores can lag — prefer today, then yesterday, then most recent.
    # All data sources (readiness, sleep, activity) use the same anchor date
    # so coach cards never mix data from different days.
    from datetime import timedelta
    today_str     = datetime.now().strftime("%Y-%m-%d")  # server UTC clock — for cache/AH fetch only
    yesterday_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

    # TIMEZONE-SAFE "today": use the most recent date in Oura data, not the server clock.
    # The Render server runs in UTC. After ~8 PM Eastern (midnight UTC) the server's
    # calendar date rolls forward by one day, making server "yesterday" = user's "today".
    # Oura records dates in the user's local time, so the max Oura date is always correct.
    all_oura_dates = sorted(set(list(rm) + list(slm) + list(am)))
    oura_today     = all_oura_dates[-1] if all_oura_dates else today_str
    oura_yesterday = (
        datetime.strptime(oura_today, "%Y-%m-%d") - timedelta(days=1)
    ).strftime("%Y-%m-%d")

    # Anchor: prefer the most recent date where the sleep score is ready.
    # Oura publishes daily_sleep with score=null for several hours after waking;
    # anchor to yesterday (where everything is complete) until today's score arrives.
    def _scored(d: str, mapping: dict) -> bool:
        # score=0 means ring not worn — treat as no data, not a valid score.
        s = mapping.get(d, {}).get("score")
        return bool(s and s > 0)

    if _scored(oura_today, slm):
        anchor = oura_today
    elif _scored(oura_yesterday, slm):
        anchor = oura_yesterday
    elif slm:
        scored_dates = [d for d in sorted(slm, reverse=True) if slm[d].get("score")]
        anchor = scored_dates[0] if scored_dates else sorted(slm)[-1]
    else:
        anchor = oura_today

    t_sl  = slm.get(anchor, {})
    # Readiness and activity are processed faster than sleep — if the anchor date
    # is missing either (rare edge case), fall back to their own most-recent scored day.
    def _scored_row(mapping: dict, preferred: str) -> dict:
        # score=0 means ring not worn — skip it and find a genuinely scored day.
        row = mapping.get(preferred) or {}
        s = row.get("score")
        if s and s > 0:
            return row
        for d in sorted(mapping, reverse=True):
            s2 = mapping[d].get("score")
            if s2 and s2 > 0:
                return mapping[d]
        return row
    t_rdy = _scored_row(rm, anchor)
    t_act = _scored_row(am, anchor)

    _tt.tick("Live activity metrics todays steps  acti")
    # ── Live activity metrics (today's steps / active calories from Apple Health) ──
    # Oura's activity summary closes at midnight — t_act.steps/active_cal are
    # from the anchor date (usually yesterday).  Apple Health accumulates live
    # data from iPhone/Watch throughout the day (synced via Health Auto Export
    # every 5 min), so it has today's running total.
    #
    # Strategy: keep t_act intact (Oura data for anchor date) for coaching and
    # "Yesterday's Performance" display.  Send a separate activity_live dict
    # with today's AH data so the frontend can show a "Today so far" section.
    # Use oura_today (timezone-safe) for AH fetch — today_str is server UTC and
    # can be one day ahead of the user's local date after 8 PM ET, causing the
    # AH lookup to request a date that doesn't exist yet in the user's data.
    try:
        ah_live = ah.get_day(user_id, oura_today)
    except Exception:
        ah_live = None

    # "Yesterday's Performance" — always one day before the anchor.
    # When anchor = today, this is calendar-yesterday (the common case).
    # When anchor = yesterday (sleep not yet processed for today), we show the
    # day-before-yesterday so the card is never redundant with the main rings.
    anchor_prev_str = (
        datetime.strptime(anchor, "%Y-%m-%d") - timedelta(days=1)
    ).strftime("%Y-%m-%d")
    yesterday_activity = am.get(anchor_prev_str, {})

    # "Today So Far" = live AH data + today's Oura activity score if Oura
    # has already closed today's ring (available by mid-morning most days).
    # Use oura_today (timezone-safe) instead of server's today_str to avoid UTC drift.
    today_oura_act = am.get(oura_today, {})
    activity_live = {
        "date":       oura_today,
        "steps":      (ah_live or {}).get("steps"),
        "active_cal": (ah_live or {}).get("active_calories"),
        "score":      today_oura_act.get("score") or None,  # None if not yet available
    }
    # Full today Oura activity (for Today's Performance card — steps/cal even without AH)
    today_activity = today_oura_act
    t_act_coach = t_act  # Oura-sourced; used for coach_activity() message

    # Oura sleep sessions and daily scores both use WAKE date.
    # When today's session hasn't been processed yet (smm[anchor] missing),
    # fall back to Apple Health data — the Oura app syncs to AH immediately,
    # so AH has the data hours before Oura's public API does.
    t_sm = smm.get(anchor, {})
    if not t_sm:
        try:
            ah_day = ah.get_day(user_id, anchor)
            if ah_day and (ah_day.get("sleep_hours") or ah_day.get("hrv")):
                sh  = ah_day.get("sleep_hours") or 0
                sdh = ah_day.get("sleep_deep_hours") or 0
                srh = ah_day.get("sleep_rem_hours") or 0
                t_sm = {
                    "total":         int(sh  * 3600) if sh  else None,
                    "deep":          int(sdh * 3600) if sdh else None,
                    "rem":           int(srh * 3600) if srh else None,
                    "hrv":           ah_day.get("hrv"),
                    "rhr":           ah_day.get("resting_hr"),
                    "efficiency":    None,
                    "bedtime_start": None,
                    "sleep_need":    None,
                    "_source":       "apple_health",
                }
        except Exception:
            pass

    # Build coaching — pass oura_today so it uses the correct timezone-safe date
    coaching = generate_coaching(rm, slm, am, smm, oura_today=oura_today)
    coaches  = {
        "overall":  coach_overall(t_rdy, t_sm),
        "sleep":    coach_sleep(t_sl, t_sm),
        "activity": coach_activity(t_act),
    }

    # Trend (last 30 days)
    trend = _build_trend(rm, slm, am, smm, days=30)

    _tt.tick("Training Load ACWR")
    # ── Training Load (ACWR) ──────────────────────────────────────────────────
    # Acute:Chronic Workload Ratio using active calories as load proxy.
    # Zones: <0.8 under-trained | 0.8–1.3 optimal | 1.3–1.5 caution | >1.5 high risk
    all_days_sorted = sorted(set(list(rm) + list(am)))
    today_dt = datetime.now().date()

    def _load_window(n_days):
        vals = []
        for d in all_days_sorted:
            try:
                dd = datetime.strptime(d, "%Y-%m-%d").date()
            except ValueError:
                continue
            if 0 <= (today_dt - dd).days < n_days:
                v = am.get(d, {}).get("active_cal")
                if v is not None:
                    vals.append(v)
        return sum(vals) / len(vals) if vals else None

    acute  = _load_window(7)   # 7-day avg load
    chronic = _load_window(28) # 28-day avg load
    acwr = round(acute / chronic, 2) if acute and chronic and chronic > 0 else None

    if acwr is None:
        load_zone, load_label, load_color = "unknown", "Not enough data", "#6b7280"
    elif acwr < 0.8:
        load_zone, load_label, load_color = "low",      "Under-trained",  "#3b82f6"
    elif acwr <= 1.3:
        load_zone, load_label, load_color = "optimal",  "Optimal load",   "#22c55e"
    elif acwr <= 1.5:
        load_zone, load_label, load_color = "caution",  "High load",      "#f59e0b"
    else:
        load_zone, load_label, load_color = "danger",   "Overreaching",   "#ef4444"

    training_load = {
        "acwr":         acwr,
        "acute_avg":    round(acute)  if acute  else None,
        "chronic_avg":  round(chronic) if chronic else None,
        "zone":         load_zone,
        "label":        load_label,
        "color":        load_color,
        "acute_days":   7,
        "chronic_days": 28,
    }

    _tt.tick("Readiness Forecast")
    # ── Readiness Forecast ────────────────────────────────────────────────────
    # Predict tomorrow's readiness from recent trend, HRV trajectory, sleep debt.
    recent_rdy = [rm[d]["score"] for d in sorted(rm)[-5:] if rm[d].get("score") is not None]
    recent_hrv = [smm[d]["hrv"]  for d in sorted(smm)[-5:] if smm.get(d, {}).get("hrv") is not None]

    base = sum(recent_rdy[-3:]) / len(recent_rdy[-3:]) if recent_rdy else 70

    # HRV trend adjustment
    hrv_adj = 0
    if len(recent_hrv) >= 2:
        hrv_delta = recent_hrv[-1] - recent_hrv[0]
        hrv_adj = max(-6, min(6, round(hrv_delta * 0.5)))

    # Sleep debt adjustment (7-day)
    TARGET_SLEEP = 7.5 * 3600
    recent_totals = [smm[d].get("total") for d in sorted(smm)[-7:] if smm.get(d, {}).get("total")]
    sleep_debt_s  = sum(max(0, TARGET_SLEEP - (t or 0)) for t in recent_totals)
    sleep_debt_h  = sleep_debt_s / 3600
    sleep_adj = 3 if sleep_debt_h < 2 else (-3 if sleep_debt_h < 8 else -7)

    forecast_score = int(max(30, min(100, round(base + hrv_adj + sleep_adj))))
    if forecast_score >= 85:
        fc_label, fc_color = "Prime day ahead",    "#22c55e"
    elif forecast_score >= 70:
        fc_label, fc_color = "Good recovery",      "#84cc16"
    elif forecast_score >= 55:
        fc_label, fc_color = "Moderate readiness", "#f59e0b"
    else:
        fc_label, fc_color = "Rest recommended",   "#ef4444"

    readiness_forecast = {
        "score":      forecast_score,
        "label":      fc_label,
        "color":      fc_color,
        "hrv_adj":    hrv_adj,
        "sleep_adj":  sleep_adj,
        "base":       round(base),
    }

    _tt.tick("Longevity Score")
    # ── Longevity Score ───────────────────────────────────────────────────────
    # Independent reads fetched concurrently (2026-11-03: each was a
    # sequential ~100 ms round trip on the event loop; together they were
    # a full second of the dashboard).
    async def _pf(fn, *a, **k):
        try:
            return await asyncio.to_thread(fn, *a, **k)
        except Exception:
            return None
    def _bp_systolic():
        rows = bp.list_readings(user_id, days=7)
        vals = [r["systolic"] for r in rows if r.get("systolic") is not None]
        if vals:
            return round(sum(vals) / len(vals))
        rows30 = bp.list_readings(user_id, days=30, limit=1)
        return rows30[0]["systolic"] if rows30 and rows30[0].get("systolic") is not None else None
    _pf_profile, _pf_ah_sum, _pf_we, _pf_labs, _pf_bp = await asyncio.gather(
        _pf(_get_profile, user_id),
        _pf(ah.get_summary, user_id, days=30),
        _pf(nutr.get_weight_entries, user_id),
        _pf(bioage.latest_labs, user_id),
        _pf(_bp_systolic),
    )
    try:
        _profile = _pf_profile or {}
        _ah_sum  = _pf_ah_sum or {}

        # Body fat: most recent manual weight log (BackNine Body & Weight card)
        # wins over Apple Health. Same precedence model as VO2 max — when a user
        # logs a fresh measurement in BackNine, that's a deliberate action and
        # should immediately update the Longevity Score instead of being shadowed
        # by an older AH reading from a scale sync.
        _we_body_fat: Optional[float] = None
        try:
            _we = _pf_we or []
            _we_with_bf = [e for e in reversed(_we) if e.get("body_fat_pct") is not None]
            _we_body_fat = _we_with_bf[0]["body_fat_pct"] if _we_with_bf else None
        except Exception:
            _we_body_fat = None

        _ah_body_fat = (
            _we_body_fat
            or _ah_sum.get("today", {}).get("body_fat_percentage")
            or _ah_sum.get("latest_body_fat_pct")
        )

        # VO2 Max: manual profile entry → Apple Health → Oura cardiovascular_age.
        # Manual override wins so the "edit" button on the Longevity card actually
        # takes effect. Users typically edit because they have better data than
        # what the automatic estimates produced (Cooper test, Apple Watch trust,
        # etc.). To revert to automatic, the user clears the profile field.
        _vo2 = (_profile.get("vo2_max")
                or _ah_sum.get("today", {}).get("vo2_max")
                or oura_vo2_max)

        # HRV / RHR walkback: when today's sleep hasn't been published by
        # Oura yet (typical 4–8h lag after wake), `t_sm` contains SpO₂ but
        # no hrv/rhr. Falling through to None would make the Longevity
        # Score render "Connect Apple Health or Oura" hints for users who
        # ARE connected — confusing. Walk back through cached nights to use
        # the most recent value instead.
        def _most_recent_smm(field: str):
            for _d in sorted(smm, reverse=True):
                _v = smm.get(_d, {}).get(field)
                if _v is not None:
                    return _v
            return None

        # Pull latest lab markers for the new cardiometabolic band.
        # Same source biological_age uses — one round-trip either way.
        _cardio_labs = _pf_labs or {}

        # Source-priority resolver (David 2026-08-11).
        # Oura wins where Oura measures. Apple Health fills in for
        # metrics Oura can't measure (VO2 max, body fat, BP) AND for
        # sleep/HRV/RHR/steps when the user doesn't have Oura at all
        # (Apple Watch users get the same Longevity Score coverage).
        # Records the source per metric so the frontend can badge it.
        _lon_sources: dict[str, str] = {}

        # HRV — Oura preferred, AH fallback
        _hrv = t_sm.get("hrv") if t_sm.get("hrv") is not None else _most_recent_smm("hrv")
        if _hrv is None:
            # Fall back to Apple Health overnight HRV
            for _d in sorted(am, reverse=True)[:7]:
                _ah_hrv = am.get(_d, {}).get("hrv")
                if _ah_hrv is not None:
                    _hrv = _ah_hrv
                    _lon_sources["hrv"] = "apple_health"
                    break
        else:
            _lon_sources["hrv"] = "oura"

        # RHR — Oura preferred, AH fallback
        _rhr = t_sm.get("rhr") if t_sm.get("rhr") is not None else _most_recent_smm("rhr")
        if _rhr is None:
            for _d in sorted(am, reverse=True)[:7]:
                _ah_rhr = am.get(_d, {}).get("resting_hr")
                if _ah_rhr is not None:
                    _rhr = _ah_rhr
                    _lon_sources["rhr"] = "apple_health"
                    break
        else:
            _lon_sources["rhr"] = "oura"

        # Sleep hours — Oura preferred (7-day avg of nightly totals in seconds),
        # AH fallback (uses apple_health_daily.sleep_hours)
        _oura_sleep_vals = [smm[d]["total"] / 3600 for d in sorted(smm, reverse=True)[:7]
                            if smm.get(d, {}).get("total")]
        if _oura_sleep_vals:
            _sleep_hours = round(sum(_oura_sleep_vals) / len(_oura_sleep_vals), 1)
            _lon_sources["sleep"] = "oura"
        else:
            _ah_sleep_vals = [am[d]["sleep_hours"] for d in sorted(am, reverse=True)[:7]
                              if am.get(d, {}).get("sleep_hours")]
            _sleep_hours = round(sum(_ah_sleep_vals) / len(_ah_sleep_vals), 1) if _ah_sleep_vals else None
            if _sleep_hours is not None:
                _lon_sources["sleep"] = "apple_health"

        # Steps — Oura preferred (David's explicit call). Oura's `am` cache
        # includes daily step counts from the ring. Fall back to Apple Health
        # daily steps for non-Oura users.
        _oura_steps_vals = [am[d]["steps"] for d in sorted(am, reverse=True)[:7]
                            if am.get(d, {}).get("steps")]
        if _oura_steps_vals:
            _steps = round(sum(_oura_steps_vals) / len(_oura_steps_vals))
            _lon_sources["steps"] = "oura"
        else:
            _ah_steps_vals: list[int] = []
            # For AH-only users, `am` here is empty. The apple_health_daily
            # equivalent is loaded elsewhere — pull via ah.get_data quickly.
            try:
                _ah_recent = ah.get_data(user_id, days=7)
                _ah_steps_vals = [int(r["steps"]) for r in _ah_recent
                                  if r.get("steps") is not None]
            except Exception:
                pass
            _steps = round(sum(_ah_steps_vals) / len(_ah_steps_vals)) if _ah_steps_vals else None
            if _steps is not None:
                _lon_sources["steps"] = "apple_health"

        # VO2 max, body fat — Apple Health only (Oura doesn't measure)
        if _vo2 is not None:
            _lon_sources["vo2_max"] = "apple_health"
        if _ah_body_fat is not None:
            _lon_sources["body_fat"] = "apple_health"

        # Cardio labs are lab entries (manual or OCR uploaded)
        for _lab_key, _sc_key in [("blood_pressure_systolic", "bp_systolic"),
                                   ("hba1c", "hba1c"),
                                   ("ldl", "ldl"),
                                   ("crp_hs", "hscrp")]:
            if _cardio_labs.get(_lab_key) is not None:
                _lon_sources[_sc_key] = "labs"

        _lon_metrics = {
            "hrv":                 _hrv,
            "rhr":                 _rhr,
            "vo2_max":             _vo2,
            "body_fat_percentage": _ah_body_fat,
            "cardio_labs":         _cardio_labs,
            "sleep_hours":         _sleep_hours,
            "steps":               _steps,
            "sources":             _lon_sources,
        }
        longevity_score = lon.compute(_lon_metrics, _profile)

        # Persist today's score for the trend line, and (once) backfill history
        # from the Oura cache so the user sees a real curve immediately.
        # Keyed on the Oura anchor date so the live point lines up with the
        # backfilled series. Best-effort — never breaks the dashboard.
        lonh.ensure_history(
            user_id, anchor, longevity_score, _profile,
            vo2_max=_vo2, body_fat=_ah_body_fat,
        )
    except Exception:
        longevity_score = {"score": None, "grade": None, "components": {}}

    _tt.tick("Manual sleep David 20260812 185  the Jul")
    # ── Manual sleep (David 2026-08-12, #185 — the Julie bug) ────────────
    # Manual sleep entries land in device_readings but nothing read them
    # back, so the SleepQuickLogCard kept re-prompting after a successful
    # save ("it wouldn't save"). Surface the latest manual sleep within
    # the past 2 days so the card can see it and downstream consumers
    # can use it.
    manual_sleep = None
    try:
        _db_ms = get_supabase()
        if _db_ms:
            _since_ms = (datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat()
            _res_ms = (_db_ms.table("device_readings")
                         .select("date, value, metadata")
                         .eq("user_id", user_id)
                         .eq("source", "manual")
                         .eq("metric", "sleep_hours")
                         .gte("date", _since_ms)
                         .order("date", desc=True)
                         .limit(1)
                         .execute())
            if _res_ms.data:
                _row_ms = _res_ms.data[0]
                manual_sleep = {
                    "date":  _row_ms.get("date"),
                    "hours": float(_row_ms.get("value")),
                }
    except Exception:
        manual_sleep = None

    _tt.tick("Weekly Health Span Score David 20260811")
    # ── Weekly Health Span Score (David 2026-08-11) ──────────────────────
    # Behavioral/process score — sleep habits, movement, adherence,
    # check-in, hydration, CPAP. Distinct from Biological Age (which
    # measures clinical state). See backend/healthspan.py for design.
    def _healthspan_block():
        try:
            _capabilities = (_profile.get("enabled_capabilities") or []) if _profile else []
            out = hspan.compute(
                user_id, oura_today, am, smm, _profile, capabilities=_capabilities,
            )
            try:
                out["trend"] = hspan.persist_and_delta(user_id, oura_today, out)
            except Exception:
                out["trend"] = None
            return out
        except Exception:
            log.exception("healthspan compute failed for %s", user_id)
            return {
                "score": None, "grade": "No data",
                "components": {}, "bands_present": 0,
                "max_possible": 0, "caveat": "",
                "trend": None,
            }

    def _bioage_block():
        try:
            _bio_metrics = {
                "hrv":                     _lon_metrics.get("hrv"),
                "rhr":                     _lon_metrics.get("rhr"),
                "vo2_max":                 _lon_metrics.get("vo2_max"),
                "body_fat_percentage":     _lon_metrics.get("body_fat_percentage"),
                "sleep_hours":             _lon_metrics.get("sleep_hours"),
                "blood_pressure_systolic": _pf_bp,
            }
            out = bioage.compute(_bio_metrics, _profile, labs=(_pf_labs or {}))
            try:
                out["trend"] = bioage.persist_and_delta(user_id, oura_today, out)
            except Exception:
                out["trend"] = None
            return out
        except Exception:
            log.exception("biological_age compute failed for %s", user_id)
            return {
                "biological_age": None, "chronological_age": None,
                "delta_years": None, "confidence": "low", "n_markers": 0,
                "components": [], "caveat": "",
            }

    # Health Span and Bio Age are independent until the projection —
    # run both at once (2026-11-03: ~1 s each, sequential, on the loop).
    weekly_healthspan, biological_age = await asyncio.gather(
        asyncio.to_thread(_healthspan_block), asyncio.to_thread(_bioage_block),
    )

    _tt.tick("Biological Age David 20260807")
    # ── Biological Age (David 2026-08-07) — computed above alongside Health
    # Span; only the Age Projection (needs the Health Span score) is here.
    try:
        biological_age["projection"] = bioage.project(
            biological_age, weekly_healthspan.get("score")
        )
    except Exception:
        biological_age["projection"] = None

    _tt.tick("Prediction tracking")
    # ── Prediction tracking ───────────────────────────────────────────────────
    # Save today's forecast as tomorrow's prediction, fill in any past actuals,
    # then compute accuracy history for the gamification card.
    # Use oura_today (Oura-anchored local date) not server UTC — avoids saving
    # for the wrong date after 8 PM ET when the UTC clock rolls forward.
    oura_tomorrow_str = (
        datetime.strptime(oura_today, "%Y-%m-%d") + timedelta(days=1)
    ).strftime("%Y-%m-%d")

    def _pred_block():
        prd.save_prediction(user_id, oura_tomorrow_str, forecast_score)
        prd.fill_actuals(user_id, rm)
        return prd.compute_accuracy(prd.get_history(user_id, days=60))

    def _freshness_block():
        out = {"oura_age": None, "oura_sync": None, "ah_age": None, "any_fresh": False, "within_yellow": True}
        try:
            out["oura_age"] = freshness.oura_data_age_hours(user_id)
            out["oura_sync"] = freshness.oura_last_sync_iso(user_id)
        except Exception:
            pass
        try:
            out["ah_age"] = freshness.apple_health_data_age_hours(user_id)
        except Exception:
            pass
        try:
            out["any_fresh"] = freshness.any_source_fresh(user_id)
            out["within_yellow"] = freshness.any_source_within_yellow(user_id)
        except Exception:
            pass
        return out

    # The tail used to be ~40 sequential round trips (4.3 s measured
    # 2026-11-03). Everything here is independent — run it concurrently.
    _tail = await asyncio.gather(
        _pf(_pred_block),
        _pf(_freshness_block),
        _pf(oc.last_fetched_at, user_id),
        _pf(_ah_last_synced_at, user_id),
    )
    pred_accuracy = _tail[0] or {}
    _fr = _tail[1] or {}
    _oura_synced_at, _ah_synced_at = _tail[2], _tail[3]
    oura_age, oura_sync, ah_age = _fr.get("oura_age"), _fr.get("oura_sync"), _fr.get("ah_age")

    # Latest data date
    all_days = sorted(set(list(rm) + list(slm) + list(am)))
    data_through = all_days[-1] if all_days else today_str

    payload = {
        "generated":    datetime.now(timezone.utc).isoformat(),
        "data_through": data_through,
        "provider":     "oura",
        "today": {
            "date":               anchor,             # Oura data anchor (often yesterday)
            "calendar_today":     oura_today,         # Timezone-safe "today" from Oura data
            "local_today":        _user_local_today_iso(request),  # user's actual calendar date (X-User-Local-Date)
            "oura_synced_at":     _oura_synced_at,     # last cache write — shown on the Scorecard
            "apple_health_synced_at": _ah_synced_at,  # last apple_health_daily write (Chris 2026-10-27)
            "refreshing":         bg_refreshing,                   # client should re-pull once in ~15s
            "readiness":          t_rdy,
            "sleep":              t_sl,
            "activity":           t_act,              # Oura activity for anchor (coach card)
            "yesterday_activity": yesterday_activity, # Day before anchor's Oura activity
            "activity_live":      activity_live,      # AH live + today's Oura score
            "today_activity":     today_activity,     # Full Oura activity for oura_today
            "sleep_model":        t_sm,
        },
        "training_load":       training_load,
        "readiness_forecast":  readiness_forecast,
        "prediction_accuracy": pred_accuracy,
        "longevity_score":     longevity_score,
        "weekly_healthspan":   weekly_healthspan,
        "biological_age":      biological_age,
        "manual_sleep":        manual_sleep,
        "trend":    trend,
        "coaches":  coaches,
        "coaching": coaching,
        # New — single source of truth for "how old is this data" that
        # every tile / card / AI surface reads from.
        "freshness": {
            "oura": {
                "data_age_hours":  oura_age,
                "last_sync":       oura_sync,
                "is_stale":        (oura_age is not None and oura_age > freshness.STALE_THRESHOLD_HOURS),
                "is_fresh":        (oura_age is not None and oura_age <= freshness.FRESH_THRESHOLD_HOURS),
            },
            "apple_health": {
                "data_age_hours":  ah_age,
                "is_stale":        (ah_age is not None and ah_age > freshness.STALE_THRESHOLD_HOURS),
                "is_fresh":        (ah_age is not None and ah_age <= freshness.FRESH_THRESHOLD_HOURS),
            },
            # New meta-signal (Chris fix): the block-variant banner
            # should only fire when NO source is producing fresh data.
            # A former-Oura user now on Apple Watch + Fitbit + manual
            # was getting the "Oura is old" nag despite having current
            # data flowing in from other sources. Frontend gates the
            # big banner on `all_sources_stale` instead of the per-
            # source `is_stale`.
            "any_source_fresh":   bool(_fr.get("any_fresh")),
            "all_sources_stale":  not _fr.get("within_yellow", True),
            "stale_threshold_hours": freshness.STALE_THRESHOLD_HOURS,
            "fresh_threshold_hours": freshness.FRESH_THRESHOLD_HOURS,
        },
    }

    # Both read Supabase; run them off the event loop (they mutate payload in place).
    await asyncio.to_thread(_attach_provisional_qyl, payload, user_id)
    await asyncio.to_thread(_apply_baseline_reset, payload, user_id, smm, anchor)

    # If tokens were just refreshed, write the new JWT cookie in the response
    if refreshed_session:
        resp = JSONResponse(payload)
        _set_session_cookie(resp, refreshed_session)
        return resp

    _tt.tick("end")
    if request.query_params.get("debug_timing"):
        payload["_timing"] = _tt.report()
    if _tt.total_ms() > 2000:
        log.warning("dashboard slow for %s: %s", user_id[:12], _tt.report())
    return payload


def _apply_baseline_reset(payload: dict, user_id: str, smm: dict, anchor: str) -> None:
    """Baseline reset (David 2026-09-26): when the profile has a
    baseline_reset_date, replace the manufacturer's readiness score in
    payload["today"] with BackNine's, computed from the same HRV/RHR but
    against a baseline that starts at the reset. See baseline.py. The
    manufacturer's number is kept as oura_score for transparency."""
    try:
        import baseline as bl
        prof = _get_profile(user_id) or {}
        info = bl.reset_info(prof)
        if not info:
            payload["readiness_baseline"] = None
            return
        bn = bl.backnine_readiness(smm, anchor, info["date"])
        today = payload.get("today") or {}
        rdy = dict(today.get("readiness") or {})
        oura_score = rdy.get("score")
        # "Use Oura when it's right, be better when it's wrong" (David
        # 2026-10-09). Oura's readiness baseline is a rolling ~2-3 month
        # window, so a reset only matters while that window still holds
        # pre-reset nights. Override ONLY when the reset is <90 days old
        # AND the two scores disagree by 8+ points; otherwise Oura's
        # number stands so the rings match the Oura app exactly.
        override = False
        reset_age_days = None
        try:
            reset_age_days = (date.fromisoformat(anchor) - date.fromisoformat(info["date"])).days
        except Exception:
            pass
        # Direction matters (David 2026-10-17: Oura 87, BackNine 72). The
        # contamination the reset guards against makes Oura score the
        # post-CPAP HRV as a DECLINE — i.e. Oura too LOW. Oura being
        # HIGHER than our two-input estimate is not that failure; it's a
        # simple model disagreeing with a richer one, and the simple one
        # must not win. So: override only when BackNine > Oura by 8+, and
        # only inside Oura's ~2-month trend window (60 days).
        if bn and oura_score is not None and reset_age_days is not None:
            override = reset_age_days < 60 and (int(bn["score"]) - int(oura_score)) >= 8
        elif bn and oura_score is None:
            override = True  # nothing from Oura — BackNine's is all we have
        backnine_score = (bn or {}).get("score")
        if not override:
            bn = None
        if bn:
            rdy["score"] = bn["score"]
            rdy["oura_score"] = oura_score
            rdy["source"] = "backnine"
            today["readiness"] = rdy
            payload["today"] = today
            # The coach verdict under the rings is derived from the
            # readiness score — regenerate it so it can't contradict
            # the number it sits beneath.
            try:
                _sm = (smm or {}).get(anchor) or {}
                coaches = payload.get("coaches") or {}
                coaches["overall"] = coach_overall(rdy, _sm)
                payload["coaches"] = coaches
            except Exception:
                pass
        payload["readiness_baseline"] = {
            "reset_date":    info["date"],
            "reason":        info["reason"],
            "applied":       bool(bn),
            "baseline_days": (bn or {}).get("baseline_days"),
            "oura_score":    oura_score,
            "backnine_score": backnine_score,
            "reset_age_days": reset_age_days,
        }
    except Exception:
        log.exception("baseline reset failed for %s", user_id)
        payload["readiness_baseline"] = None


def _attach_provisional_qyl(payload: dict, user_id: str) -> None:
    """Instant first-value (David 2026-09-21, competitive review): every
    recovery app in the category shows a number within minutes of
    install; BackNine showed nothing until a tracker synced. Now a user
    with just an age (and sex) on their profile gets a STARTING QYL —
    the actuarial baseline for their age, bonus 0 — labeled provisional
    so it's honest, and replaced automatically the moment Bio Age can
    compute (≥3 markers). Attached only when the real projection is
    absent."""
    try:
        bio = payload.get("biological_age") or {}
        if bio.get("healthy_years"):
            payload["provisional_qyl"] = None
            return
        prof = _get_profile(user_id) or {}
        age = prof.get("age")
        sex = prof.get("biological_sex") or "male"
        hy = bioage.healthy_years(int(age), sex, None) if age else None
        if hy:
            hy["provisional"] = True
            hy["chronological_age"] = int(age)
        payload["provisional_qyl"] = hy
    except Exception:
        payload["provisional_qyl"] = None


# ── Longevity Score history ─────────────────────────────────────────────────

@app.get("/api/longevity/history")
def get_longevity_history(request: Request, days: int = 90):
    """Return the user's Longevity Score trend plus convenience deltas.

    Shape:
      {
        "history": [{date, score, grade, biological_age_delta}, ...],  # asc
        "summary": {current, delta_7d, delta_30d, count, first_date}
      }
    """
    session = _require_session(request)
    user_id = session["user_id"]

    try:
        history = lonh.get_history(user_id, days=days)
    except Exception:
        history = []

    summary = {
        "current":    None,
        "delta_7d":   None,
        "delta_30d":  None,
        "count":      len(history),
        "first_date": history[0]["date"] if history else None,
    }

    if history:
        current = history[-1]["score"]
        summary["current"] = current

        def _score_near(days_ago: int):
            """Score from the point closest to `days_ago` days before the latest."""
            target = datetime.strptime(history[-1]["date"], "%Y-%m-%d").date() - timedelta(days=days_ago)
            best = None
            best_gap = None
            for h in history[:-1]:
                d = datetime.strptime(h["date"], "%Y-%m-%d").date()
                gap = abs((d - target).days)
                # Only count points at/older than the target window so we compare
                # against the past, not a day just before today.
                if d <= target + timedelta(days=2) and (best_gap is None or gap < best_gap):
                    best, best_gap = h["score"], gap
            return best

        s7  = _score_near(7)
        s30 = _score_near(30)
        if s7 is not None:
            summary["delta_7d"] = current - s7
        if s30 is not None:
            summary["delta_30d"] = current - s30

    return {"history": history, "summary": summary}


# ── Wearables ─────────────────────────────────────────────────────────────────

@app.get("/api/wearables")
def list_wearables(request: Request):
    session = _require_session(request)
    return {
        "connected": [
            {
                "provider": session["provider"],
                "connected_at": None,
            }
        ],
        "available": [
            {"provider": "oura",        "name": "Oura Ring",     "status": "connected" if session["provider"] == "oura" else "available"},
            {"provider": "apple_health","name": "Apple Health",  "status": "available"},
            {"provider": "garmin",      "name": "Garmin",        "status": "coming_soon"},
            {"provider": "whoop",       "name": "WHOOP",         "status": "coming_soon"},
            {"provider": "fitbit",      "name": "Fitbit",        "status": "coming_soon"},
        ],
    }


@app.delete("/api/wearables/{provider}")
def disconnect_wearable(provider: str, request: Request, response: Response):
    session = _require_session(request)
    if session.get("provider") != provider:
        raise HTTPException(status_code=404, detail="Wearable not connected")
    # Same attribute-mirror requirement as /auth/logout — see comment there.
    response.delete_cookie(
        key=_session_cookie_name(),
        path="/",
        httponly=True,
        secure=True,
        samesite="none",
    )
    db = get_supabase()
    if db and session.get("user_id"):
        db.table("wearable_connections").delete().eq("user_id", session["user_id"]).eq("provider", provider).execute()
    return {"status": "disconnected"}


# ── Nutrition ─────────────────────────────────────────────────────────────────

@app.get("/api/nutrition/foods/search")
def search_foods(request: Request, q: str = ""):
    _require_session(request)
    return {"results": nutr.search_foods(q)}


def _valid_ymd(s: str) -> bool:
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except (TypeError, ValueError):
        return False


# ── Device-local date helpers ─────────────────────────────────────────────────
# Render runs UTC. After ~4pm PT, datetime.now() server-side rolls to tomorrow
# while the user's clock still says today. Every endpoint that asks "what's
# today for this user?" must read from the client instead.
#
# Convention: the frontend api.ts request() wrapper sets X-User-Local-Date on
# every call. Helpers below pull from that header. They also accept query/body
# overrides where the existing endpoint already plumbed one. Anything that
# wants "the user's today" should call these and never call datetime.now()
# directly.

def _user_local_today(request: Request) -> date:
    """The user's device-local 'today' as a date. Reads X-User-Local-Date
    (set by the frontend api wrapper). Falls back to UTC server time + a
    warning log so we can find callers bypassing the wrapper."""
    raw = (request.headers.get("X-User-Local-Date") or "").strip()
    if raw and _valid_ymd(raw):
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            pass
    # Anything reaching this log line is a request that didn't go through the
    # api.ts wrapper — likely an external Shortcut/webhook OR a stale client.
    print(f"[tz] X-User-Local-Date missing on {request.url.path} — falling back to UTC", flush=True)
    return datetime.now().date()


def _user_local_today_iso(request: Request) -> str:
    """ISO string form of _user_local_today() — most callers want this."""
    return _user_local_today(request).isoformat()


@app.get("/api/nutrition/today")
def get_today_nutrition(request: Request, date: Optional[str] = None):
    session  = _require_session(request)
    uid      = session["user_id"]
    # Prefer the caller's local date (the client knows the user's timezone).
    # Falling back to server time would use UTC and roll over too early/late,
    # which made evening meals reappear as "today" the next morning.
    today    = date if (date and _valid_ymd(date)) else _user_local_today_iso(request)
    meals    = nutr.get_meals(today, uid)
    settings = nutr.get_settings(uid)
    totals = {
        "calories": sum(m["calories"] for m in meals),
        "protein":  round(sum(m["protein"] for m in meals), 1),
        "carbs":    round(sum(m["carbs"]   for m in meals), 1),
        "fat":      round(sum(m["fat"]     for m in meals), 1),
    }
    return {"date": today, "meals": meals, "totals": totals, "settings": settings}


@app.post("/api/nutrition/meals")
async def log_meal(request: Request):
    session = _require_session(request)
    uid     = session["user_id"]
    body    = await request.json()
    today   = _user_local_today_iso(request)
    entry   = nutr.add_meal(
        body.get("date", today),
        body["name"],
        body["calories"],
        body["protein"],
        body["carbs"],
        body["fat"],
        body.get("meal_type", "meal"),
        user_id=uid,
    )
    return entry


@app.post("/api/nutrition/meals/batch")
async def log_meals_batch(request: Request):
    """Log several food items at once (from AI parse, recents, etc.)."""
    session = _require_session(request)
    uid     = session["user_id"]
    body    = await request.json()
    today   = _user_local_today_iso(request)
    date_str = body.get("date", today)
    out = []
    for m in (body.get("meals") or []):
        name = (m.get("name") or "").strip()
        if not name:
            continue
        out.append(nutr.add_meal(
            date_str, name,
            m.get("calories") or 0, m.get("protein") or 0,
            m.get("carbs") or 0, m.get("fat") or 0,
            "meal", user_id=uid,
        ))
    return {"meals": out}


@app.get("/api/nutrition/recent")
def get_recent_foods(request: Request):
    """Distinct recently-logged foods for one-tap re-logging."""
    session = _require_session(request)
    return {"foods": nutr.recent_foods(session["user_id"])}


@app.post("/api/nutrition/parse-text")
async def parse_meal_text(request: Request):
    """Turn a free-text meal description into draft food items via Claude."""
    _require_session(request)
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    try:
        return {"items": nai.parse_text(text)}
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not parse meal: {e}")


@app.post("/api/nutrition/parse-photo")
async def parse_meal_photo(request: Request):
    """Turn a meal photo into draft food items via Claude vision.
    Body: { image: <base64 string>, media_type: "image/jpeg" }."""
    _require_session(request)
    body = await request.json()
    image = body.get("image") or ""
    media_type = body.get("media_type") or "image/jpeg"
    if not image:
        raise HTTPException(status_code=400, detail="image is required")
    try:
        return {"items": nai.parse_photo(image, media_type)}
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not read photo: {e}")


@app.delete("/api/nutrition/meals/{meal_id}")
def remove_meal(meal_id: str, request: Request, date: str = None):
    session = _require_session(request)
    uid     = session["user_id"]
    today   = date or _user_local_today_iso(request)
    ok = nutr.delete_meal(today, meal_id, uid)
    if not ok:
        raise HTTPException(status_code=404, detail="Meal not found")
    return {"status": "deleted"}


@app.patch("/api/nutrition/meals/{meal_id}")
async def edit_meal(meal_id: str, request: Request):
    """Edit a single logged meal. Body may contain any of: name, calories,
    protein, carbs, fat, meal_type. Anything else is ignored."""
    session = _require_session(request)
    uid     = session["user_id"]
    body    = await request.json()
    updated = nutr.update_meal(meal_id, uid, body)
    if not updated:
        raise HTTPException(status_code=404, detail="Meal not found or nothing to update")
    return updated


@app.get("/api/nutrition/weight")
def get_weight(request: Request):
    session = _require_session(request)
    return {"entries": nutr.get_weight_entries(session["user_id"])}


# ── Blood pressure log ────────────────────────────────────────────────────────
# Manual entry now; Apple Health Withings/Omron syncs flow through the AH
# sync path later. Anchors the cardiovascular signals for the Doctor's
# Report PDF.

@app.get("/api/bp")
def list_bp(request: Request, days: int = 90):
    session = _require_session(request)
    return {
        "readings": bp.list_readings(session["user_id"], days=days),
        "summary":  bp.summary(session["user_id"], days=30),
    }


@app.post("/api/bp")
async def log_bp(request: Request):
    session = _require_session(request)
    body    = await request.json()
    today   = _user_local_today_iso(request)
    try:
        saved = bp.log_reading(
            user_id     = session["user_id"],
            systolic    = int(body["systolic"]),
            diastolic   = int(body["diastolic"]),
            pulse       = int(body["pulse"]) if body.get("pulse") else None,
            when        = body.get("date") or today,
            time_of_day = (body.get("time_of_day") or "morning"),
            notes       = body.get("notes"),
            source      = "manual",
        )
    except (KeyError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not saved:
        raise HTTPException(status_code=500, detail="Couldn't save reading")
    return saved


@app.delete("/api/bp/{reading_id}")
def delete_bp(reading_id: str, request: Request):
    session = _require_session(request)
    ok = bp.delete_reading(session["user_id"], reading_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Reading not found")
    return {"status": "deleted"}


@app.get("/api/doctor-one-pager")
async def get_doctor_one_pager(request: Request, refresh: bool = False):
    """The one-page clinical summary — trends, flags, meds/supplements,
    patient-reported symptoms, latest labs. This is the primary,
    marketable doctor artifact (Fable IMPROVE #1). The seven detailed
    tab reports sit BEHIND this as specialty views.

    Freshness pass mirrors /api/doctor-report — 30-min cache TTL for
    Oura, ?refresh=1 to force a fresh pull.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    if refresh or not oc.is_fresh(user_id, max_age_hours=0.5):
        try:
            access_token, _ = await _ensure_valid_token(session)
            if access_token:
                raw = await fetch_all(access_token, days=90)
                rm, slm, am, smm = parse_oura_data(raw)
                if rm or slm or am or smm:
                    try:
                        oc.store_days(user_id, rm, slm, am, smm)
                    except Exception:
                        pass
        except Exception:
            pass
    # Fable Round 2 hygiene fix: Handoff used to be dated "tomorrow"
    # because _date.today() runs on Render (UTC) and rolls after ~5pm
    # PT while the user is still on today's date. Pass the user's
    # device-local date through so the "As of" line matches what the
    # user sees on their clock.
    local_today = _user_local_today_iso(request)
    return dop.build_one_pager(user_id, profile, today_iso=local_today)


@app.get("/api/doctor-report")
async def get_doctor_report(request: Request, days: int = 30, end: str | None = None, refresh: bool = False):
    """Aggregate BP + sleep + cardio + weight + medication stack into the
    Doctor's Report payload. Observational only — the frontend renders a
    print-friendly view the user can save as PDF and bring to their physician.

    days defaults to 30 (the doctor-friendly window). end defaults to the
    user's LOCAL today (was server UTC date — that caused the window to
    miss/include the wrong night for users west of GMT). The Oura cache
    is refreshed inline if it's older than 30 minutes so the report
    always reflects the latest sleep session, including last night.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    try:
        days_int = max(1, min(int(days), 365))
    except Exception:
        days_int = 30

    # Default the end date to the user's local today (sent by the client),
    # not the server's UTC. Falls back to ET if absent.
    if not end or not _valid_ymd(end):
        end = _user_local_today_iso(request)

    # Freshness pass — same pattern as /api/sleep/tonight. Without this,
    # the report can show 2-day-old data if the cache wasn't refreshed
    # since last night's Oura sync. Caller can also pass ?refresh=1 to
    # force a re-pull regardless of cache age.
    if refresh or not oc.is_fresh(user_id, max_age_hours=0.5):
        try:
            access_token, _ = await _ensure_valid_token(session)
            if access_token:
                raw = await fetch_all(access_token, days=max(14, days_int))
                rm, slm, am, smm = parse_oura_data(raw)
                if rm or slm or am or smm:
                    try:
                        oc.store_days(user_id, rm, slm, am, smm)
                    except Exception:
                        pass
        except Exception:
            pass

    payload = dr.build_report(user_id, profile, days=days_int, end_iso=end)
    payload["ai_narrative"] = narrate_mod.narrate("sleep", payload, profile)
    return payload


@app.get("/api/cardiometabolic-report")
def get_cardiometabolic_report(request: Request, days: int = 30, end: str | None = None):
    """Focused cardiometabolic snapshot: BP, RHR, HRV, weight, body fat,
    VO2 max. For cardiology / primary care handoffs."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    try:
        days_int = max(1, min(int(days), 365))
    except Exception:
        days_int = 30
    payload = cardio_rep.build_report(user_id, profile, days=days_int, end_iso=end)
    payload["ai_narrative"] = narrate_mod.narrate("cardio", payload, profile)
    return payload


@app.get("/api/pre-procedure-report")
def get_pre_procedure_report(request: Request):
    """Pre-surgery / pre-procedure medication & supplement reconciliation.
    No date range — reads the user's CURRENT stack and flags items affecting
    bleeding, anesthesia, or interactions."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    payload = preproc_rep.build_report(user_id, profile)
    payload["ai_narrative"] = narrate_mod.narrate("preproc", payload, profile)
    return payload


@app.get("/api/training-recovery-report")
def get_training_recovery_report(request: Request, days: int = 30, end: str | None = None):
    """Training load + recovery handoff for trainers/PTs/coaches."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    try:
        days_int = max(1, min(int(days), 365))
    except Exception:
        days_int = 30
    payload = train_rep.build_report(user_id, profile, days=days_int, end_iso=end)
    payload["ai_narrative"] = narrate_mod.narrate("training", payload, profile)
    return payload


@app.get("/api/nutrition-body-comp-report")
def get_nutrition_body_comp_report(request: Request, days: int = 30, end: str | None = None):
    """Macros + weight + InBody body composition for dietitians/RDNs."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    try:
        days_int = max(1, min(int(days), 365))
    except Exception:
        days_int = 30
    payload = nutri_rep.build_report(user_id, profile, days=days_int, end_iso=end)
    payload["ai_narrative"] = narrate_mod.narrate("nutrition", payload, profile)
    return payload


@app.get("/api/goal-progress-report")
def get_goal_progress_report(request: Request, days: int = 30, end: str | None = None):
    """User's active goal + metric trend + supporting metrics tuned to the
    goal type (body comp / recovery / VO2 / generic)."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    try:
        days_int = max(1, min(int(days), 365))
    except Exception:
        days_int = 30
    payload = goalprog_rep.build_report(user_id, profile, days=days_int, end_iso=end)
    payload["ai_narrative"] = narrate_mod.narrate("goal", payload, profile)
    return payload


# ── Daily Insight (Phase 1 of the Insight pillar) ───────────────────────
# Once a day, Claude reads 14 days of cross-domain data and surfaces ONE
# pattern + ONE action. Cached per (user, date). Rendered as a card at
# the top of the Scorecard.

@app.get("/api/insight/daily")
def get_daily_insight(request: Request):
    """Today's Daily Insight. Generates on first call of the day; returns
    cached row on subsequent calls. Best-effort — returns {insight: null}
    if generation isn't possible (no API key, sparse data, etc.) so the
    frontend can render cleanly without the card."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    today   = _user_local_today_iso(request)
    insight = di.get_or_generate(user_id, profile, today)
    return {"insight": insight}


@app.get("/api/insight/list")
def list_insights(request: Request, days: int = 90, category: Optional[str] = None):
    """All past daily insights for the user (newest first), optionally
    filtered by category. Drives the Insights Feed page."""
    session = _require_session(request)
    try:
        days_int = max(7, min(int(days), 365))
    except Exception:
        days_int = 90
    cat = (category or "").strip().lower() or None
    return {"insights": di.list_recent(session["user_id"], days=days_int, category=cat)}


@app.post("/api/insight/daily/feedback")
async def record_insight_feedback(request: Request):
    """Persist the user's 👍 / 👎 / dismiss reaction to today's insight.
    Future generations use this to bias category selection."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    date_iso = (body.get("date") or _user_local_today_iso(request)).strip()
    feedback = (body.get("feedback") or "").strip().lower()
    if feedback not in {"up", "down", "dismissed"}:
        raise HTTPException(status_code=400, detail="feedback must be one of: up, down, dismissed")
    ok = di.record_feedback(user_id, date_iso, feedback)
    return {"ok": ok}


# ── Today's Workout (Claude-prescribed daily session) ──────────────────

@app.get("/api/training/today")
def get_today_workout(request: Request):
    """Today's prescribed session. Generated on first call of day; cached
    after. Falls back to a deterministic template suggestion if Claude
    isn't available."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    today   = _user_local_today_iso(request)
    return tw.get_or_generate(user_id, profile, today)


@app.post("/api/training/today/status")
async def set_today_workout_status(request: Request):
    """Mark today's workout as started / completed / skipped."""
    session = _require_session(request)
    body    = await request.json()
    today   = _user_local_today_iso(request)
    status  = (body.get("status") or "").strip().lower()
    ok = tw.update_status(session["user_id"], today, status)
    if not ok:
        raise HTTPException(status_code=400, detail="status must be one of: started, completed, skipped")
    return {"ok": True, "status": status}


@app.post("/api/training/today/feedback")
async def set_today_workout_feedback(request: Request):
    """User says today's prescription was 👍 or 👎 — biases future
    generations (later)."""
    session = _require_session(request)
    body    = await request.json()
    today   = _user_local_today_iso(request)
    feedback = (body.get("feedback") or "").strip().lower()
    ok = tw.record_feedback(session["user_id"], today, feedback)
    if not ok:
        raise HTTPException(status_code=400, detail="feedback must be 'up' or 'down'")
    return {"ok": True}


@app.post("/api/training/today/regenerate")
def regenerate_today_workout(request: Request):
    """User asked for a different suggestion. Throws away today's cached
    row and runs the generator again."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    today   = _user_local_today_iso(request)
    return tw.regenerate(user_id, profile, today)


# ── Stack Efficacy (RETIRED 2026-07-30) ──────────────────────────────────
# Original design: for each active med/supp/peptide with 14+ days of
# post-start data, compare before-vs-after averages across HRV / RHR /
# sleep / etc. and display green/red deltas.
#
# David 2026-07-30: fundamentally unsound causal inference. When a user
# takes 15 things simultaneously and life confounders swing HRV 20%
# week-to-week, no per-item before/after can separate signal from noise.
# The color-coded delta table read as causation regardless of the
# disclaimer text. Not a prompt problem — a fundamentally wrong method.
#
# Replacement: Proven For You (/api/experiments/*) which does a real
# n-of-1 experiment on ONE variable at a time with a proper baseline
# window and Cohen's-d significance check.
#
# Endpoint kept alive (returns empty) so any cached frontend build or
# external caller doesn't break during the deprecation window.

@app.get("/api/stack/efficacy")
def get_stack_efficacy(request: Request):
    """RETIRED — returns empty. Historical events are still logged into
    stack_events for anyone who wants to rebuild an honest analytic
    later, but the auto-computed before/after view is gone. See
    /api/experiments/ledger for the honest replacement."""
    _require_session(request)
    return {
        "items": [],
        "note":  "Stack efficacy retired 2026-07-30. Use Proven For You "
                 "(commit to a 7-day test on one variable at a time) via "
                 "the 'Test for a week' button on any Daily Insight.",
    }


# ── Symptom journal + correlation (Insight Phase 2) ─────────────────────
# User logs "how do you feel today?" with tags + optional severity.
# Once 5+ symptom days exist in the window, /correlation runs a delta
# analysis comparing per-metric averages on symptom-positive vs
# symptom-free days and Claude narrates the top patterns.

@app.get("/api/symptoms/catalog")
def symptoms_catalog(request: Request):
    """Curated symptom tag list for the UI picker. Static catalog."""
    _require_session(request)
    return {"catalog": sym.SYMPTOM_CATALOG}


@app.get("/api/symptoms")
def list_symptom_logs(request: Request, days: int = 90):
    """Return the user's symptom-log rows over the window (newest first)."""
    session = _require_session(request)
    try:
        days_int = max(7, min(int(days), 365))
    except Exception:
        days_int = 90
    return {"logs": sym.list_logs(session["user_id"], days=days_int)}


@app.post("/api/symptoms")
async def log_symptoms(request: Request):
    """Insert or update today's symptom log. Body:
    { date?, symptoms: [id, ...], severity?: 'mild'|'moderate'|'severe', notes? }
    date defaults to user's local today."""
    session = _require_session(request)
    user_id = session["user_id"]
    body    = await request.json()
    date_iso = (body.get("date") or _user_local_today_iso(request)).strip()
    symptoms = body.get("symptoms") or []
    if not isinstance(symptoms, list):
        raise HTTPException(status_code=400, detail="symptoms must be a list of ids")
    severity = body.get("severity")
    notes    = body.get("notes")
    row = sym.upsert_log(user_id, date_iso, symptoms, severity=severity, notes=notes)
    return row or {}


@app.delete("/api/symptoms/{date_iso}")
def delete_symptom_log(date_iso: str, request: Request):
    session = _require_session(request)
    ok = sym.delete_log(session["user_id"], date_iso)
    if not ok:
        raise HTTPException(status_code=404, detail="No log found for that date")
    return {"status": "deleted"}


@app.get("/api/symptoms/correlation")
def symptom_correlation(request: Request, days: int = 30, symptom: Optional[str] = None):
    """Per-metric average comparison: symptom-positive vs symptom-free
    days in the window. If symptom is provided, restricts to that
    specific symptom; otherwise any symptom day counts."""
    session = _require_session(request)
    try:
        days_int = max(14, min(int(days), 180))
    except Exception:
        days_int = 30
    return sym.correlate(session["user_id"], days=days_int, symptom_id=symptom)


# ── Tokenized report share-links ─────────────────────────────────────────
# The user generates a link from any Health Report modal; the link is
# given to their doctor and renders the report in-browser without auth.
# Tokens are 32-char random base64 URLs, default 30-day expiry.

import secrets as _secrets


def _report_share_url(token: str) -> str:
    base = os.getenv("APP_BASE_URL", "https://back-nine-d28t.vercel.app")
    return f"{base.rstrip('/')}/share/{token}"


def _build_report_for_share(user_id: str, report_type: str, params: dict) -> dict:
    """Build the payload for a shared report, given its type + params."""
    profile = _get_profile(user_id) or {}
    days = int(params.get("days") or 30) if params else 30
    end  = params.get("end") if params else None
    if report_type == "sleep":
        return dr.build_report(user_id, profile, days=days, end_iso=end)
    if report_type == "cardio":
        return cardio_rep.build_report(user_id, profile, days=days, end_iso=end)
    if report_type == "preproc":
        return preproc_rep.build_report(user_id, profile)
    if report_type == "training":
        return train_rep.build_report(user_id, profile, days=days, end_iso=end)
    if report_type == "nutrition":
        return nutri_rep.build_report(user_id, profile, days=days, end_iso=end)
    if report_type == "goal":
        return goalprog_rep.build_report(user_id, profile, days=days, end_iso=end)
    if report_type == "annual":
        return annual_rep.build_report(user_id, profile)
    raise HTTPException(status_code=400, detail=f"Unknown report_type: {report_type}")


@app.post("/api/reports/share")
async def create_report_share(request: Request):
    """Generate a tokenized share link for one of the user's reports.

    Body: { report_type, params?, ttl_days? }
    Returns: { url, token, expires_at }
    """
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    report_type = (body.get("report_type") or "").strip().lower()
    valid_types = {"sleep", "cardio", "preproc", "training", "nutrition", "goal", "annual"}
    if report_type not in valid_types:
        raise HTTPException(status_code=400, detail=f"report_type must be one of {sorted(valid_types)}")
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    try:
        ttl_days = max(1, min(int(body.get("ttl_days") or 30), 90))
    except Exception:
        ttl_days = 30

    token = _secrets.token_urlsafe(24)
    expires_at = (datetime.utcnow() + timedelta(days=ttl_days)).isoformat() + "Z"

    sb = get_supabase()
    try:
        sb.table("report_shares").insert({
            "user_id":     user_id,
            "report_type": report_type,
            "params_json": params,
            "token":       token,
            "expires_at":  expires_at,
        }).execute()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Couldn't create share: {exc}")

    return {
        "url":        _report_share_url(token),
        "token":      token,
        "expires_at": expires_at,
    }


@app.get("/api/share/{token}")
def view_report_share(token: str):
    """Public endpoint — return the rendered report payload for a valid
    share token. No auth (the token IS the auth). Records the view."""
    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=503, detail="Database unavailable")

    try:
        res = (sb.table("report_shares")
                 .select("*")
                 .eq("token", token)
                 .is_("revoked_at", "null")
                 .limit(1)
                 .execute())
        rows = res.data or []
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Share lookup failed: {exc}")
    if not rows:
        raise HTTPException(status_code=404, detail="Share link not found or revoked")
    share = rows[0]

    # Expiry check
    expires_at_raw = (share.get("expires_at") or "").replace("Z", "+00:00")
    try:
        expires_at = datetime.fromisoformat(expires_at_raw)
        if expires_at < datetime.now(expires_at.tzinfo):
            raise HTTPException(status_code=410, detail="Share link expired")
    except HTTPException:
        raise
    except Exception:
        pass

    user_id     = share["user_id"]
    report_type = share["report_type"]
    params      = share.get("params_json") or {}

    payload = _build_report_for_share(user_id, report_type, params)
    payload["ai_narrative"] = narrate_mod.narrate(report_type, payload, _get_profile(user_id))

    # Record the view (best-effort).
    try:
        sb.table("report_shares").update({
            "last_viewed_at": datetime.utcnow().isoformat() + "Z",
            "view_count":     int(share.get("view_count") or 0) + 1,
        }).eq("token", token).execute()
    except Exception:
        pass

    return {
        "report_type": report_type,
        "shared_by":   _display_name_for(user_id),
        "payload":     payload,
    }


@app.post("/api/reports/share/{token}/revoke")
def revoke_report_share(token: str, request: Request):
    """Revoke a share link the user previously created. Only the owner
    of the share can revoke."""
    session = _require_session(request)
    user_id = session["user_id"]
    sb = get_supabase()
    try:
        sb.table("report_shares").update({
            "revoked_at": datetime.utcnow().isoformat() + "Z",
        }).eq("token", token).eq("user_id", user_id).execute()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"ok": True}


# ── Referral credits ──────────────────────────────────────────────────
# Reward mechanic: 1 free month per referred user who upgrades to paid.
# Today the Stripe layer isn't built, so credits stay pending and the
# Profile surfaces them as "you've referred N people · X free months
# pending" — both as motivation AND as a "we'll credit you when paid
# launches" commitment.

def _credit_referral(referrer_id: str, referee_id: str, months: int = 1) -> None:
    """Best-effort: write a pending referral credit. Called from the
    referral-acceptance flow (now) and the Stripe webhook (later)."""
    if not referrer_id or not referee_id or referrer_id == referee_id:
        return
    sb = get_supabase()
    if not sb:
        return
    try:
        sb.table("referral_credits").upsert({
            "referrer_id":   referrer_id,
            "referee_id":    referee_id,
            "month_credits": int(months),
            "status":        "pending",
        }, on_conflict="referrer_id,referee_id").execute()
    except Exception:
        pass


@app.get("/api/referral/status")
def referral_status(request: Request):
    """Profile-facing summary of the user's referral activity:
    - total people referred (rows in referral_credits where referrer_id = me)
    - total free months earned (sum of month_credits)
    - status breakdown (pending / applied / expired)
    Plus recent referee names for "you've helped X, Y, Z" copy."""
    session = _require_session(request)
    user_id = session["user_id"]
    sb = get_supabase()
    if not sb:
        return {"total_referrals": 0, "months_earned": 0, "pending_months": 0, "applied_months": 0, "recent": []}

    try:
        res = (sb.table("referral_credits")
                 .select("*")
                 .eq("referrer_id", user_id)
                 .order("created_at", desc=True)
                 .execute())
        rows = res.data or []
    except Exception:
        rows = []

    total          = len(rows)
    months_earned  = sum(int(r.get("month_credits") or 0) for r in rows)
    pending_months = sum(int(r.get("month_credits") or 0) for r in rows if r.get("status") == "pending")
    applied_months = sum(int(r.get("month_credits") or 0) for r in rows if r.get("status") == "applied")

    recent_names = []
    for r in rows[:5]:
        nm = _display_name_for(r.get("referee_id") or "")
        if nm:
            recent_names.append(nm)

    return {
        "total_referrals":  total,
        "months_earned":    months_earned,
        "pending_months":   pending_months,
        "applied_months":   applied_months,
        "recent":           recent_names,
    }


@app.get("/api/longevity/metric-history")
def get_longevity_metric_history(request: Request, metric: str, days: int = 90):
    """Per-metric history for the Longevity Score slot pop-outs.

    metric ∈ {hrv, rhr, sleep, steps, body_fat, vo2_max}.
    Returns: { metric, unit, threshold, trend: [{date, value}] }
    where `threshold` is a clinically relevant reference (e.g. 30ms HRV
    for "low-normal") that the chart renders as a dashed reference line.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        days_int = max(7, min(int(days), 365))
    except Exception:
        days_int = 90

    metric = (metric or "").strip().lower()

    try:
        # raw=True: the chart is the one place pre-reset values SHOULD
        # appear — with the reset marked, so the drop reads as what it
        # is (treatment working), not a decline.
        _, slm, am, smm = oc.get_days(user_id, days=days_int, raw=True)
    except Exception:
        slm, am, smm = {}, {}, {}
    _reset_date = oc.reset_date_for(user_id)
    _prof_r = _get_profile(user_id) or {}
    _reset_reason = (_prof_r.get("baseline_reset_reason") or "").strip() or None

    def _series_from_smm(field: str) -> list[dict]:
        out = []
        for d in sorted(smm.keys()):
            v = smm[d].get(field)
            if v is not None:
                row = {"date": d, "value": v}
                if _reset_date and d < _reset_date:
                    row["pre_reset"] = True
                out.append(row)
        return out

    if metric == "hrv":
        return {"metric": "hrv", "unit": "ms", "threshold": 30, "trend": _series_from_smm("hrv"),
                "reset_date": _reset_date, "reset_reason": _reset_reason}
    if metric == "rhr":
        return {"metric": "rhr", "unit": "bpm", "threshold": 60, "trend": _series_from_smm("rhr"),
                "reset_date": _reset_date, "reset_reason": _reset_reason}
    if metric == "sleep":
        out = []
        for d in sorted(smm.keys()):
            total = smm[d].get("total")
            if total:
                out.append({"date": d, "value": round(total / 3600, 2)})
        return {"metric": "sleep", "unit": "hrs", "threshold": 7, "trend": out}
    if metric == "steps":
        # Apple Health first (live), then Oura
        from datetime import date as _d, timedelta as _td
        out = []
        cursor = _d.today() - _td(days=days_int - 1)
        for i in range(days_int):
            day = (cursor + _td(days=i)).isoformat()
            v = None
            try:
                ah_day = ah.get_day(user_id, day)
                if ah_day and ah_day.get("steps") is not None:
                    v = ah_day["steps"]
            except Exception:
                pass
            if v is None:
                v = (am.get(day) or {}).get("steps")
            if v is not None:
                out.append({"date": day, "value": int(v)})
        return {"metric": "steps", "unit": "steps/day", "threshold": 8000, "trend": out}
    if metric == "body_fat":
        out = []
        try:
            entries = nutr.get_weight_entries(user_id) or []
        except Exception:
            entries = []
        from datetime import date as _d, timedelta as _td
        cutoff = (_d.today() - _td(days=days_int - 1)).isoformat()
        for e in sorted(entries, key=lambda r: r.get("date") or ""):
            d = e.get("date")
            bf = e.get("body_fat_pct")
            if d and bf is not None and d >= cutoff:
                out.append({"date": d, "value": bf})
        # Threshold: 15% is the men's "excellent" cutoff in our Longevity model
        return {"metric": "body_fat", "unit": "%", "threshold": 15, "trend": out}
    if metric == "vo2_max":
        prof = _get_profile(user_id) or {}
        cur = prof.get("vo2_max")
        # We don't keep per-day VO2 history yet; surface current value as a
        # single point. Reference threshold matches the Longevity model.
        from datetime import date as _d
        trend = [{"date": _d.today().isoformat(), "value": cur}] if cur is not None else []
        return {"metric": "vo2_max", "unit": "ml/kg/min", "threshold": 50, "trend": trend}

    raise HTTPException(status_code=400, detail=f"Unknown metric: {metric}")


@app.get("/api/annual-physical-report")
def get_annual_physical_report(request: Request):
    """One-page dense snapshot for the annual PCP visit. Vitals, body comp,
    activity, sleep, cardio fitness, labs, and the complete medication +
    supplement + peptide stack — all in one printable view."""
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    payload = annual_rep.build_report(user_id, profile)
    payload["ai_narrative"] = narrate_mod.narrate("annual", payload, profile)
    return payload


@app.post("/api/nutrition/weight")
async def log_weight(request: Request):
    session = _require_session(request)
    uid     = session["user_id"]
    body    = await request.json()
    today   = _user_local_today_iso(request)
    entry   = nutr.add_weight_entry(
        date_str                 = body.get("date", today),
        weight_lbs               = body["weight_lbs"],
        body_fat_pct             = body.get("body_fat_pct"),
        muscle_mass_lbs          = body.get("muscle_mass_lbs"),
        lean_mass_lbs            = body.get("lean_mass_lbs"),
        trunk_muscle_lbs         = body.get("trunk_muscle_lbs"),
        right_arm_muscle_lbs     = body.get("right_arm_muscle_lbs"),
        left_arm_muscle_lbs      = body.get("left_arm_muscle_lbs"),
        right_leg_muscle_lbs     = body.get("right_leg_muscle_lbs"),
        left_leg_muscle_lbs      = body.get("left_leg_muscle_lbs"),
        trunk_fat_lbs            = body.get("trunk_fat_lbs"),
        right_arm_fat_lbs        = body.get("right_arm_fat_lbs"),
        left_arm_fat_lbs         = body.get("left_arm_fat_lbs"),
        right_leg_fat_lbs        = body.get("right_leg_fat_lbs"),
        left_leg_fat_lbs         = body.get("left_leg_fat_lbs"),
        total_body_water_lbs     = body.get("total_body_water_lbs"),
        intracellular_water_lbs  = body.get("intracellular_water_lbs"),
        extracellular_water_lbs  = body.get("extracellular_water_lbs"),
        ecw_ratio                = body.get("ecw_ratio"),
        visceral_fat_level       = body.get("visceral_fat_level"),
        bone_mineral_content_lbs = body.get("bone_mineral_content_lbs"),
        bmr_kcal                 = body.get("bmr_kcal"),
        inbody_score             = body.get("inbody_score"),
        user_id                  = uid,
    )
    # Activity feed event — best-effort
    try:
        frd.record_event(
            uid,
            "weight_logged",
            {
                "weight_lbs":   body.get("weight_lbs"),
                "body_fat_pct": body.get("body_fat_pct"),
            },
            user_name=_display_name_for(uid),
        )
    except Exception:
        pass
    return entry


@app.delete("/api/nutrition/weight/{entry_id}")
def remove_weight(entry_id: str, request: Request):
    session = _require_session(request)
    ok = nutr.delete_weight_entry(entry_id, session["user_id"])
    if not ok:
        raise HTTPException(status_code=404, detail="Entry not found")
    return {"status": "deleted"}


@app.get("/api/nutrition/settings")
def get_nutrition_settings(request: Request):
    session = _require_session(request)
    return nutr.get_settings(session["user_id"])


@app.post("/api/nutrition/settings")
async def update_nutrition_settings(request: Request):
    session = _require_session(request)
    body    = await request.json()
    return nutr.save_settings(body, session["user_id"])


@app.get("/api/nutrition/summary")
async def get_nutrition_summary(request: Request, date: Optional[str] = None):
    session = _require_session(request)
    uid     = session["user_id"]
    # Oura is optional here — the endpoint returns useful data even for
    # users without a ring. Fetch active calories only when we have a
    # valid token; otherwise skip the Oura call entirely.
    # Active calories from the Oura CACHE, not a live Oura API call. This
    # endpoint was hitting Oura for 14 days on every Scorecard open —
    # 2.2 s of server time measured 2026-11-03 — for a number the
    # 20-minute refresh loop already keeps current.
    active_cals: dict[str, int] = {}
    try:
        _, _, am, _ = await asyncio.to_thread(oc.get_days, uid, 14)
        active_cals = {d: am[d].get("active_cal", 0) for d in am if am[d].get("active_cal")}
    except Exception:
        active_cals = {}
    today_str = date if (date and _valid_ymd(date)) else None
    return await asyncio.to_thread(nutr.weekly_summary, active_cals, uid, today_str)


# ── Training ──────────────────────────────────────────────────────────────────

@app.get("/api/training/exercises/search")
def search_exercises(request: Request, q: str = ""):
    _require_session(request)
    return {"results": trn.search_exercises(q)}


@app.get("/api/training/workouts")
def get_workouts(request: Request, days: int = 30):
    session = _require_session(request)
    user_id = session["user_id"]
    workouts = trn.get_workouts(user_id, days)
    # Annotate every lifting exercise with a PR / progression badge. Pure
    # enrichment — non-lifting exercises pass through untouched and the
    # function is no-op-safe if Supabase / history is unavailable.
    workouts = exprog.annotate_workouts(user_id, workouts)
    return {"workouts": workouts}


@app.get("/api/activity/timeline")
def get_activity_timeline(request: Request, days: int = 7):
    """Unified chronological activity feed (David 2026-08-11, #184):
    everything the user DID in the window — manual workouts, Oura-
    detected workouts (walks, runs, Pilates, strength), Oura sessions
    (meditation, breathing), naps, and lifestyle tags (sauna, ice bath,
    cryotherapy, hot bath, CPAP…). One list, newest first.

    This is the 'surface everything from Oura' ask — the data was
    already collected in training_workouts + oura_tags but never shown
    in one place."""
    session = _require_session(request)
    user_id = session["user_id"]
    days    = max(1, min(31, days))
    since   = (datetime.now(timezone.utc).date() - timedelta(days=days - 1)).isoformat()

    items: list[dict] = []
    db = get_supabase()
    if db:
        # Workouts / sessions / naps (manual + Oura-imported)
        try:
            res = (db.table("training_workouts")
                     .select("date, type, kind, source, activity, duration_min, "
                             "avg_hr, calories_kcal, distance_meters, notes, logged_at")
                     .eq("user_id", user_id)
                     .gte("date", since)
                     .order("date", desc=True)
                     .limit(100)
                     .execute())
            for r in (res.data or []):
                kind = r.get("kind") or "workout"
                activity = (r.get("activity") or r.get("type") or "workout")
                emoji = {
                    "nap": "🛌", "sauna": "🧖", "meditation": "🧘",
                    "breathing": "😮‍💨", "walking": "🚶", "running": "🏃",
                    "cycling": "🚴", "swimming": "🏊", "pilates": "🤸",
                    "strength_training": "🏋️", "yoga": "🧘",
                    "hiking": "🥾", "golf": "⛳", "tennis": "🎾", "rowing": "🚣",
                    "elliptical": "🏃", "hiit": "🔥", "stair_climbing": "🪜",
                    "pickleball": "🏓", "dance": "💃", "core_training": "🧘",
                }.get(str(activity).lower(), "💪" if kind != "session" else "✨")
                items.append({
                    "date":       r.get("date"),
                    "kind":       "session" if kind == "session" else "workout",
                    "source":     r.get("source") or "manual",
                    "label":      r.get("type") or "Workout",
                    "emoji":      emoji,
                    "duration_min":    r.get("duration_min"),
                    "avg_hr":          r.get("avg_hr"),
                    "calories_kcal":   r.get("calories_kcal"),
                    "distance_meters": r.get("distance_meters"),
                    "notes":      r.get("notes") or None,
                    "ts":         r.get("logged_at"),
                })
        except Exception:
            pass

        # Lifestyle tags from Oura (sauna, cryo, hot bath, CPAP, alcohol…)
        try:
            res_t = (db.table("oura_tags")
                       .select("tag_type_code, comment, start_day, start_time")
                       .eq("user_id", user_id)
                       .gte("start_day", since)
                       .order("start_day", desc=True)
                       .limit(100)
                       .execute())
            TAG_META = {
                "tag_sleep_sauna":         ("🧖", "Sauna"),
                "tag_generic_sauna":       ("🧖", "Sauna"),
                "tag_generic_cryotherapy": ("🧊", "Cryotherapy"),
                "tag_sleep_late_hotbath":  ("🛁", "Hot bath"),
                "tag_generic_icebath":     ("🧊", "Ice bath"),
                "tag_generic_cpap":        ("😴", "CPAP"),
                "tag_generic_alcohol":     ("🍷", "Alcohol"),
                "tag_generic_caffeine":    ("☕", "Caffeine"),
                "tag_generic_meditation":  ("🧘", "Meditation"),
                "tag_generic_travel":      ("✈️", "Travel"),
                "tag_generic_sick":        ("🤒", "Sick day"),
                "tag_generic_stress":      ("😣", "Stressful day"),
            }
            for r in (res_t.data or []):
                code = r.get("tag_type_code") or ""
                emoji, label = TAG_META.get(code, ("🏷️",
                    code.replace("tag_generic_", "").replace("tag_sleep_", "")
                        .replace("_", " ").title() or "Tag"))
                items.append({
                    "date":   r.get("start_day"),
                    "kind":   "tag",
                    "source": "oura",
                    "label":  label,
                    "emoji":  emoji,
                    "notes":  r.get("comment") or None,
                    "ts":     r.get("start_time"),
                })
        except Exception:
            pass

    items.sort(key=lambda i: (i.get("date") or "", i.get("ts") or ""), reverse=True)
    return {"days": days, "items": items}


@app.get("/api/oura/events-debug")
async def oura_events_debug(request: Request):
    """Diagnostic (David 2026-08-11): live-fetch Oura workouts/sessions/
    naps/tags with the user's token and report counts + samples. Used to
    debug why workout imports stalled after July 6 while tags kept
    flowing. Safe to leave in — auth-gated, read-only."""
    session = _require_session(request)
    user_id = session["user_id"]
    access_token = session.get("access_token")
    if not access_token:
        db = get_supabase()
        if db:
            try:
                r = (db.table("oura_connections").select("access_token")
                       .eq("user_id", user_id).limit(1).execute())
                if r.data:
                    access_token = r.data[0].get("access_token")
            except Exception:
                pass
    if not access_token:
        return {"error": "no oura token for this user"}

    out: dict = {}
    for name, fn in (("workouts", oura_fetch_workouts),
                     ("sessions", oura_fetch_sessions),
                     ("naps",     oura_fetch_naps),
                     ("tags",     oura_fetch_tags)):
        try:
            data = await fn(access_token, days=30)
            out[name] = {
                "count":  len(data or []),
                "sample": (data or [])[:3],
            }
        except Exception as exc:
            out[name] = {"error": str(exc)[:200]}

    # Core daily endpoints — raw status codes + body snippets on failure.
    # Added 2026-08-25: daily_readiness silently stopped returning data
    # (all-null readiness since ~Aug 11) while daily_sleep/daily_activity
    # kept working, and the swallowed error left us blind. This shows
    # exactly what Oura says for each endpoint.
    import httpx as _httpx
    _end   = datetime.now().strftime("%Y-%m-%d")
    _start = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    _hdrs  = {"Authorization": f"Bearer {access_token}"}
    core = {}
    async with _httpx.AsyncClient(timeout=20) as _c:
        for _name, _path in (("daily_readiness", "daily_readiness"),
                             ("daily_sleep",     "daily_sleep"),
                             ("daily_activity",  "daily_activity")):
            try:
                _r = await _c.get(
                    f"https://api.ouraring.com/v2/usercollection/{_path}"
                    f"?start_date={_start}&end_date={_end}", headers=_hdrs)
                _n = None
                try:
                    _n = len((_r.json() or {}).get("data", []))
                except Exception:
                    pass
                core[_name] = {
                    "status": _r.status_code,
                    "count":  _n,
                    "body_snippet": None if _r.status_code == 200 else _r.text[:300],
                }
            except Exception as exc:
                core[_name] = {"error": str(exc)[:200]}
    out["core_endpoints"] = core
    return out


@app.get("/api/training/lifetime-prs")
def get_lifetime_prs(request: Request, limit: int = 10):
    """User's current lifetime PR per exercise (recency-sorted). Surfaced for a
    future 'Your PRs' panel; endpoint shipped now so the data is in place."""
    session = _require_session(request)
    return {"prs": exprog.compute_lifetime_prs(session["user_id"], limit=limit)}


@app.get("/api/training/exercise-history")
def get_exercise_history(request: Request, name: str):
    """Full per-session history for one exercise — powers the tap-through
    history modal on Recent Workouts. Returns chronological sessions plus
    the lifetime PR and current consecutive-week streak for this lift."""
    session = _require_session(request)
    return exprog.exercise_history(session["user_id"], name)


@app.get("/api/training/load")
def get_training_load(request: Request):
    """Combined payload powering the new Training tab cards:
      • weekly_volume — 12 ISO weeks for the sparkline
      • deload_recommendation — rules-driven 'consider a deload' prompt
      • muscle_balance — 7d muscle-group coverage + imbalance note
    Single endpoint to keep the Training tab to one extra request."""
    session = _require_session(request)
    return tload.build_payload(session["user_id"])


@app.get("/api/nutrition/today-coach")
def get_nutrition_today_coach(request: Request, local_now: Optional[str] = None):
    """Powers the new NutritionCoachCard at the top of the Nutrition tab —
    pace check, protein streak, next-meal hint. Re-uses the same data the
    /api/nutrition/today endpoint pulls (consumed totals + settings) and
    pivots into the coach voice."""
    session = _require_session(request)
    uid     = session["user_id"]
    today   = _user_local_today_iso(request)
    meals   = nutr.get_meals(today, uid)
    settings = nutr.get_settings(uid)
    consumed = {
        "calories": sum(m["calories"] for m in meals),
        "protein":  sum(m["protein"]  for m in meals),
        "carbs":    sum(m["carbs"]    for m in meals),
        "fat":      sum(m["fat"]      for m in meals),
    }
    return nut_extras.build_payload(uid, today, consumed, settings, local_now)


@app.get("/api/community/weekly-recap")
def get_weekly_recap(request: Request, week: Optional[str] = None):
    """Weekly recap aggregator — last 7-day numbers across Training, Nutrition,
    and Sleep plus a Coach Al voice headline. Optional ?week=YYYY-MM-DD
    selects a specific ISO-week anchor (any date inside that Mon-Sun)."""
    session = _require_session(request)
    return wrecap.build_payload(session["user_id"], week)


@app.post("/api/community/weekly-recap/share")
async def share_weekly_recap(request: Request):
    """Post the user's weekly recap into the friend PulseFeed. Body may carry
    an optional `week` anchor; defaults to the current week. Returns the
    inserted activity_event row (or null if no friends yet — share is still
    self-visible on the feed)."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    week = (body.get("week") or "").strip() or None
    recap = wrecap.build_payload(user_id, week)
    if not recap.get("has_content"):
        raise HTTPException(status_code=400, detail="Nothing to share yet — log a workout, meal, or sleep night this week first.")

    profile = _get_profile(user_id) or {}
    user_name = (profile.get("name") or "").strip() or "Friend"

    share_payload = wrecap.build_share_payload(recap)
    event = frd.record_event(
        user_id=user_id,
        event_type="weekly_recap",
        payload=share_payload,
        user_name=user_name,
    )
    # Also announce into the user's groups so the chat surfaces the share.
    try:
        cag.announce_weekly_recap_shared(user_id, share_payload)
    except Exception:
        pass
    return {"event": event, "recap": recap}


@app.post("/api/community/weekly-recap/share-external")
async def share_weekly_recap_external(request: Request):
    """Generate a Twitter/LinkedIn-ready copy string plus a referral URL
    for the user to paste into an external channel. Unlike the in-app
    share above, this one is for OUTSIDE the app — the referral loop.

    Returns:
      { share_text: str, share_url: str, referral_code: str }

    We keep the copy short enough for Twitter (< 280 chars including
    URL) and warm — "this is what I did this week, come do it with me"
    is a stronger hook than raw stats. Referral URL points at the app
    root with ?ref=<code>; the code is the same stable one used
    everywhere else in the referral loop, so the ledger works
    transparently.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    week  = (body.get("week") or "").strip() or None
    recap = wrecap.build_payload(user_id, week)
    if not recap.get("has_content"):
        raise HTTPException(status_code=400, detail="Nothing to share yet — log a workout, meal, or sleep night this week first.")

    # Grab or mint the user's referral code — this is what stamps any
    # signup that comes from the shared URL.
    try:
        referral = frd.get_or_create_referral(user_id, _display_name_for(user_id))
        code = referral.get("code") or ""
    except Exception:
        code = ""

    # Short share text — pulls one highlight, keeps it under 200 chars
    # so a URL still fits within Twitter's 280-char cap.
    highlight = (recap.get("highlight") or recap.get("headline") or "").strip()
    if highlight and len(highlight) > 160:
        highlight = highlight[:157].rstrip() + "…"

    t = recap.get("training", {}) or {}
    n = recap.get("nutrition", {}) or {}
    s = recap.get("sleep", {})    or {}

    bullets = []
    if t.get("workouts"):
        bullets.append(f"{t['workouts']} sessions")
    if n.get("days_logged"):
        bullets.append(f"{n['days_logged']} days dialed in on nutrition")
    if s.get("avg_hours"):
        try:
            bullets.append(f"{float(s['avg_hours']):.1f}h avg sleep")
        except Exception:
            pass
    line = " · ".join(bullets[:3])

    base_url = os.getenv("FRONTEND_URL", "https://back-nine-d28t.vercel.app").rstrip("/")
    share_url = f"{base_url}?ref={code}" if code else base_url

    if highlight and line:
        share_text = f"BackNine week wrap: {highlight}\n{line}\nCome do it with me → {share_url}"
    elif highlight:
        share_text = f"BackNine week wrap: {highlight}\nCome do it with me → {share_url}"
    elif line:
        share_text = f"BackNine this week: {line}\nCome do it with me → {share_url}"
    else:
        share_text = f"Another good week on BackNine. Come do it with me → {share_url}"

    return {
        "share_text":    share_text,
        "share_url":     share_url,
        "referral_code": code,
    }


@app.get("/api/sleep/tonight")
async def get_tonight_sleep(request: Request, refresh: bool = False):
    """Tonight's Sleep prescription — recommended bedtime/lights-out window,
    sleep debt, streak, last-night recap, and Coach Al's voice note. Lives
    at the top of the Scorecard (Sleep view).

    Cache strategy is more aggressive here than the dashboard endpoint
    because sleep is uniquely time-sensitive on mornings: when a user
    syncs the ring twice in one night (5am wake → back to bed → 9am
    wake), Oura's API has both sessions by mid-morning but our normal
    2h cache TTL would still serve the first-sync data, undercounting
    the user's total sleep AND inflating debt. Here we refresh whenever
    the cache for today is older than 30 minutes, or whenever the
    caller passes ?refresh=1 (manual refresh button on the card).
    """
    session = _require_session(request)
    user_id = session["user_id"]
    today   = _user_local_today_iso(request)

    # Try to refresh first — best-effort, never block the response if Oura
    # is misbehaving. The card always renders from cache after.
    if refresh or not oc.is_fresh(user_id, max_age_hours=0.5):
        try:
            access_token, _ = await _ensure_valid_token(session)
            if access_token:
                raw = await fetch_all(access_token, days=14)
                rm, slm, am, smm = parse_oura_data(raw)
                if rm or slm or am or smm:
                    try:
                        oc.store_days(user_id, rm, slm, am, smm)
                    except Exception:
                        pass
        except Exception:
            pass

    return ts.build_payload(user_id, today)


@app.get("/api/sleep/debt-debug")
def get_sleep_debt_debug(request: Request):
    """Returns the full per-night breakdown of how our sleep debt was
    calculated — what need we used per night, what actual sleep we read,
    raw gap, capped gap, and final total. Used when our number disagrees
    with the Oura app so the user can see exactly what's driving the
    discrepancy. Returns only the requesting user's own data."""
    session = _require_session(request)
    today   = _user_local_today_iso(request)
    return ts.debug_breakdown(session["user_id"], today)


@app.post("/api/sleep/target")
async def set_sleep_target(request: Request):
    """Set the user's personal sleep target hours on their profile.
    Used as the per-night need when Oura's API doesn't return sleep_need.
    Body: { hours: number } — accepts 4.0–12.0."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    try:
        hours = float(body.get("hours"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="hours must be a number (e.g. 6.82)")
    if not (4.0 <= hours <= 12.0):
        raise HTTPException(status_code=400, detail="hours must be between 4 and 12")
    db = get_supabase()
    if not db:
        raise HTTPException(status_code=503, detail="storage unavailable")
    try:
        # Upsert on user_id so this works whether or not the profile row exists.
        existing = db.table("user_profiles").select("user_id").eq("user_id", user_id).execute()
        if existing.data:
            db.table("user_profiles").update({"sleep_target_hours": hours}).eq("user_id", user_id).execute()
        else:
            db.table("user_profiles").insert({"user_id": user_id, "sleep_target_hours": hours}).execute()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True, "sleep_target_hours": hours}


@app.get("/api/sleep/oura-raw-debug")
async def get_oura_raw_debug(request: Request):
    """Live pull from Oura's sleep endpoint, returning the raw session
    records for the last 3 days. Lets us diagnose split-sleep / sleep_need
    / type-classification issues without guessing: if Oura's API isn't
    returning a late_nap or a sleep_need field, no parser tweak fixes that.

    Trims each record to just the fields we care about so the response
    stays small and readable in the debug modal."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        access_token, _ = await _ensure_valid_token(session)
        if not access_token:
            return {"error": "No Oura token — connect Oura first."}
        raw = await fetch_all(access_token, days=3)
    except Exception as e:
        return {"error": f"Live Oura fetch failed: {e}"}

    sleep_recs = (raw or {}).get("sleepDetail", {}).get("data", []) or []
    trimmed = []
    for rec in sleep_recs[-12:]:  # last ~12 records max — covers 3 nights even with splits
        trimmed.append({
            "day":                   rec.get("day"),
            "type":                  rec.get("type"),
            "total_sleep_duration":  rec.get("total_sleep_duration"),
            "total_sleep_h":         round((rec.get("total_sleep_duration") or 0) / 3600, 2) if rec.get("total_sleep_duration") else None,
            "bedtime_start":         rec.get("bedtime_start"),
            "bedtime_end":           rec.get("bedtime_end"),
            "efficiency":            rec.get("efficiency"),
            "sleep_need_raw":        rec.get("sleep_need"),
            "deep_sleep_duration":   rec.get("deep_sleep_duration"),
            "rem_sleep_duration":    rec.get("rem_sleep_duration"),
            "awake_time":            rec.get("awake_time"),
        })
    return {
        "user_id":        user_id,
        "parser_version": ts.SLEEP_LOGIC_VERSION,
        "session_count":  len(sleep_recs),
        "sessions":       trimmed,
        "note":           "Live pull from Oura. If a date here has multiple type entries (e.g. long_sleep + late_nap) but our cache shows only one combined total, the parser ran with old code — confirm parser_version matches latest deploy.",
    }


@app.post("/api/training/workouts")
async def log_workout(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    today = _user_local_today_iso(request)
    entry = trn.add_workout(
        user_id      = user_id,
        date_str     = body.get("date", today),
        workout_type = body.get("type", "lifting"),
        exercises    = body.get("exercises", []),
        duration_min = body.get("duration_min"),
        notes        = body.get("notes", ""),
        # Cardio fields — silently passed through; ignored for non-cardio rows.
        activity        = body.get("activity"),
        distance_meters = body.get("distance_meters"),
        avg_hr          = body.get("avg_hr"),
        calories_kcal   = body.get("calories_kcal"),
    )
    # Activity feed event — best-effort, never blocks the response
    try:
        frd.record_event(
            user_id,
            "workout_logged",
            {
                "type":         body.get("type", "lifting"),
                "duration_min": body.get("duration_min"),
                "name":         f"a {body.get('type', 'lifting')} workout",
            },
            user_name=_display_name_for(user_id),
        )
    except Exception:
        pass

    # PR detection → Coach Al announces into group chats. We annotate this
    # one workout against the user's full history; any exercise tagged
    # `pr` triggers a group-chat post (deduped per (user, lift, date) so
    # logging twice doesn't double-post).
    try:
        annotated = exprog.annotate_workouts(user_id, [entry])
        for ex in (annotated[0].get("exercises") if annotated else []) or []:
            if not isinstance(ex, dict):
                continue
            prog = ex.get("progression") or {}
            if prog.get("kind") != "pr":
                continue
            sets = ex.get("sets") or []
            if not sets:
                continue
            best = max(sets, key=lambda s: float(s.get("weight_lbs") or 0))
            cag.announce_pr(
                member_user_id = user_id,
                exercise_name  = ex.get("name") or "lift",
                e1rm_lbs       = int(ex.get("e1rm_lbs") or 0),
                top_weight_lbs = int(best.get("weight_lbs") or 0),
                top_reps       = int(best.get("reps") or 0),
            )
    except Exception:
        pass
    return entry


@app.delete("/api/training/workouts/{workout_id}")
def remove_workout(workout_id: str, request: Request):
    session = _require_session(request)
    ok = trn.delete_workout(session["user_id"], workout_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Workout not found")
    return {"status": "deleted"}


@app.patch("/api/training/workouts/{workout_id}")
async def edit_workout(workout_id: str, request: Request):
    """Edit headline fields on a logged workout. Body may include: date, type,
    duration_min, notes, activity, distance_meters, avg_hr, calories_kcal.
    Anything else is silently ignored."""
    session = _require_session(request)
    body    = await request.json()
    updated = trn.update_workout(session["user_id"], workout_id, body)
    if not updated:
        raise HTTPException(status_code=404, detail="Workout not found or nothing to update")
    return updated


@app.get("/api/training/templates")
def list_training_templates(request: Request):
    session = _require_session(request)
    return {"templates": trn.get_templates(session["user_id"])}


@app.get("/api/training/system-templates")
def list_system_templates(request: Request):
    """Curated workout program library — PPL, 5/3/1, Tactical Barbell, etc.
    Skewed toward strength and sustainability for any adult. Static data;
    no DB read. The user browses these and starts a session from the
    detail view; that creates a workout with the exercises prefilled."""
    _require_session(request)
    return {"templates": sys_tmpl.list_system_templates()}


@app.get("/api/training/system-templates/{template_id}")
def get_system_template(template_id: str, request: Request):
    """Fetch a single curated template (sessions + exercises) for the
    Start-a-Session flow."""
    _require_session(request)
    t = sys_tmpl.get_system_template(template_id)
    if not t:
        raise HTTPException(status_code=404, detail="Template not found")
    return t


@app.post("/api/training/parse-workout")
async def parse_workout(request: Request):
    """Turn a free-text workout description into structured exercises via Claude."""
    _require_session(request)
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    try:
        return tai.parse_workout(text)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not parse workout: {e}")


@app.post("/api/training/templates")
async def save_training_template(request: Request):
    session = _require_session(request)
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    return trn.add_template(
        session["user_id"],
        name,
        body.get("type", "lifting"),
        body.get("exercises", []),
    )


@app.delete("/api/training/templates/{template_id}")
def remove_training_template(template_id: str, request: Request):
    session = _require_session(request)
    ok = trn.delete_template(session["user_id"], template_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Routine not found")
    return {"status": "deleted"}


@app.get("/api/training/recommendation")
async def get_training_recommendation(request: Request):
    session = _require_session(request)
    access_token, _ = await _ensure_valid_token(session)
    # Pull today's readiness & HRV from Oura
    readiness_score = 70
    hrv = None
    try:
        raw = await fetch_all(access_token, days=7)
        rm, _, _, smm = parse_oura_data(raw)
        today_str = _user_local_today_iso(request)
        rdy = rm.get(today_str) or (rm[sorted(rm)[-1]] if rm else {})
        sm  = smm.get(today_str) or (smm[sorted(smm)[-1]] if smm else {})
        readiness_score = rdy.get("score", 70) or 70
        hrv = sm.get("hrv")
    except Exception:
        pass
    recent = trn.get_workouts(session["user_id"], days=7)
    return trn.daily_recommendation(readiness_score, hrv, recent)


@app.post("/api/training/stretch-routine")
async def get_stretch_routine(request: Request):
    _require_session(request)
    body = await request.json()
    muscle_groups    = body.get("muscle_groups", [])
    duration_target  = body.get("duration_min", 10)
    return trn.generate_stretch_routine(muscle_groups, duration_target)


@app.get("/api/training/weekly-plan")
def get_weekly_plan(request: Request):
    session = _require_session(request)
    settings = trn.get_settings(session["user_id"])
    return trn.generate_weekly_plan(settings)


@app.get("/api/training/settings")
def get_training_settings(request: Request):
    session = _require_session(request)
    return trn.get_settings(session["user_id"])


@app.post("/api/training/settings")
async def update_training_settings(request: Request):
    session = _require_session(request)
    body = await request.json()
    return trn.save_settings(session["user_id"], body)


# ── Labs ──────────────────────────────────────────────────────────────────────

@app.get("/api/labs")
def get_labs(request: Request):
    session = _require_session(request)
    entries = lbs.get_entries(session["user_id"])
    # Attach scoring to each entry
    return {"entries": [{"scored": lbs.score_entry(e), **e} for e in entries]}


@app.post("/api/labs")
async def log_lab(request: Request):
    session  = _require_session(request)
    uid      = session["user_id"]
    body     = await request.json()
    today    = _user_local_today_iso(request)
    notes    = body.pop("notes", "")
    date_str = body.pop("date", today)
    body.pop("id",        None)
    body.pop("logged_at", None)
    body.pop("scored",    None)
    entry = lbs.add_entry(date_str, body, notes, uid)
    return {**entry, "scored": lbs.score_entry(entry)}


@app.delete("/api/labs/{entry_id}")
def remove_lab(entry_id: str, request: Request):
    session = _require_session(request)
    ok = lbs.delete_entry(entry_id, session["user_id"])
    if not ok:
        raise HTTPException(status_code=404, detail="Lab entry not found")
    return {"status": "deleted"}


@app.get("/api/labs/reference-ranges")
def get_reference_ranges(request: Request):
    _require_session(request)
    return {"ranges": lbs.REFERENCE_RANGES, "groups": lbs.LAB_GROUPS}


@app.post("/api/labs/import-pdf")
async def import_lab_pdf(request: Request, file: UploadFile = File(...)):
    _require_session(request)
    contents = await file.read()
    date_str, extracted = lbs.parse_pdf(contents)
    return {
        "date":      date_str or _user_local_today_iso(request),
        "extracted": extracted,   # {marker_key: float}
        "count":     len(extracted),
    }


@app.get("/api/account/export")
def account_export(request: Request):
    """Full data export as a JSON blob. Right-to-portability primitive.
    Streams every row keyed by this user across the entire schema."""
    import account_lifecycle as _acct
    session = _require_session(request)
    return _acct.export(session["user_id"])


@app.post("/api/account/delete")
def account_request_delete(request: Request):
    """Request account deletion — stamps a 7-day grace window. Live
    device tokens are revoked immediately so nothing keeps writing to
    the account. The actual cascade delete is done by a separate purge
    job after the grace window elapses (admin manual until job lands)."""
    import account_lifecycle as _acct
    session = _require_session(request)
    try:
        return _acct.request_delete(session["user_id"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/account/delete/cancel")
def account_cancel_delete(request: Request):
    """Undo a pending deletion. Clears the timestamps on profiles."""
    import account_lifecycle as _acct
    session = _require_session(request)
    try:
        return _acct.cancel_delete(session["user_id"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/account/deletion-status")
def account_deletion_status(request: Request):
    """Render-driver for the banner: returns { scheduled_at,
    grace_days_remaining } during the grace window, {} otherwise."""
    import account_lifecycle as _acct
    session = _require_session(request)
    pending = _acct.pending_deletion(session["user_id"])
    return pending or {}


@app.get("/api/training-flags")
def api_list_training_flags(request: Request, days: int = 14):
    """Recent injury/discomfort flags for the user."""
    import training_flags as _tf
    session = _require_session(request)
    return {"flags": _tf.recent_flags(session["user_id"], days=days)}


@app.get("/api/training-flags/today")
def api_today_training_flag(request: Request):
    """The most recent flag for today, if any. Used by the Training tab
    to show a 'Recovery day active' banner and by ai_context."""
    import training_flags as _tf
    session = _require_session(request)
    today   = _user_local_today_iso(request)
    return {"flag": _tf.today_flag(session["user_id"], today)}


@app.post("/api/training-flags")
async def api_create_training_flag(request: Request):
    """Log an injury/discomfort/illness/fatigue flag for a given day.
    Body: { flag_type, body_area?, severity?, notes?, date? }."""
    import training_flags as _tf
    session = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    date = (body.get("date") or "").strip() or _user_local_today_iso(request)
    try:
        row = _tf.log_flag(
            session["user_id"],
            flag_type=(body.get("flag_type") or "").strip(),
            date_str=date,
            body_area=body.get("body_area"),
            severity=body.get("severity"),
            notes=body.get("notes"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"flag": row}


@app.delete("/api/training-flags/{flag_id}")
def api_delete_training_flag(request: Request, flag_id: str):
    import training_flags as _tf
    session = _require_session(request)
    ok = _tf.dismiss_flag(session["user_id"], flag_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Flag not found")
    return {"status": "deleted"}


@app.get("/api/stack/adherence/today")
def get_stack_adherence_today(request: Request, local_now: Optional[str] = None,
                              for_date: Optional[str] = None):
    """Stack checklist — every med/supp/peptide from profile grouped
    by time-of-day (morning/midday/evening/anytime). Summary is
    time-window-aware (unchecked evening items at 9am aren't counted
    as missed). `local_now` is the user's naive-local ISO — powers
    the current-hour gate.

    `for_date` (optional, YYYY-MM-DD): fetch the snapshot for a past
    day instead of today. Used by the 7-day backfill picker so users
    can log evening meds they forgot to check off last night, etc.
    Capped at 7 days back by the frontend — server also treats
    anything past 30 days as suspicious and falls back to today.
    David 2026-08-07."""
    import stack_adherence as _sa
    from datetime import date as _d, timedelta as _td
    session = _require_session(request)
    user_id = session["user_id"]
    profile = _get_profile(user_id) or {}
    today   = _user_local_today_iso(request)

    target = today
    if for_date:
        try:
            requested = _d.fromisoformat(for_date)
            today_dt  = _d.fromisoformat(today)
            delta_days = (today_dt - requested).days
            if 0 <= delta_days <= 30:
                target = for_date
            # else: silently fall back to today (never trust >30d back)
        except Exception:
            pass

    hour: Optional[int] = None
    if local_now:
        try:
            hour = int(datetime.fromisoformat(local_now.replace("Z", "+00:00")).hour)
        except Exception:
            hour = None
    # When looking at a past day, force hour=23 so ALL time windows
    # count as "open" — the user is looking back on a completed day,
    # not the middle of it. Prevents an evening med from showing as
    # "not yet time" when reviewing yesterday.
    if target != today:
        hour = 23
    return _sa.today_snapshot(user_id, target, profile, current_hour=hour)


@app.post("/api/stack/adherence")
async def log_stack_adherence(request: Request):
    """Toggle a stack item's taken status for a day. Body:
    { item_kind, item_name, taken, date?, notes? }."""
    import stack_adherence as _sa
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    date = (body.get("date") or "").strip() or _user_local_today_iso(request)
    try:
        row = _sa.log_adherence(
            user_id,
            date_str    = date,
            item_kind   = (body.get("item_kind") or "").strip(),
            item_name   = (body.get("item_name") or "").strip(),
            taken       = bool(body.get("taken", True)),
            notes       = body.get("notes"),
            time_of_day = body.get("time_of_day"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"row": row}


# ── Capability toggles + CPAP tracking ────────────────────────────────────
#
# David 2026-08-06. Optional integrations (CPAP, CGM, migraine, cycle,
# rehab) surface only for users who turn them on in Profile → Devices
# & Trackers. Cards check the capability flag before rendering, so a
# user with none of these turned on sees a clean dashboard. Auto-enable
# on first data write means new users don't have to hunt for a setting
# to unlock a feature.

@app.get("/api/profile/capabilities")
def api_get_capabilities(request: Request):
    import cpap as _cpap
    session = _require_session(request)
    user_id = session["user_id"]
    return {"enabled": _cpap.get_enabled_capabilities(user_id)}


@app.put("/api/profile/capabilities")
async def api_put_capabilities(request: Request):
    """Overwrite the user's capability list. Body: { enabled: [str, ...] }."""
    import cpap as _cpap
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    enabled = body.get("enabled") or []
    if not isinstance(enabled, list):
        raise HTTPException(status_code=400, detail="`enabled` must be a list")
    try:
        cleaned = _cpap.set_enabled_capabilities(user_id, enabled)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"enabled": cleaned}


@app.post("/api/cpap/log")
async def api_cpap_log(request: Request):
    """Log a nightly CPAP session. Body:
    { date?, usage_hours, mask_seal_score?, events_per_hour?,
      total_score?, notes? }.
    Missing `date` defaults to the user's local yesterday (CPAP logs
    describe *last* night's sleep). Auto-enables the 'cpap' capability
    on first successful write so the card is unlocked automatically."""
    import cpap as _cpap
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    # Default date = user's local yesterday. CPAP scoring is nightly
    # and users typically log in the morning about the night that
    # just ended, so anchoring to yesterday's local date is the right
    # UX default. (If the client passes an explicit `date`, use that.)
    from datetime import date as _d, timedelta as _td
    _today = _user_local_today_iso(request)
    try:
        default_date = (_d.fromisoformat(_today) - _td(days=1)).isoformat()
    except Exception:
        default_date = _today
    date = (body.get("date") or "").strip() or default_date
    try:
        row = _cpap.log_nightly(
            user_id,
            date_str        = date,
            usage_hours     = body.get("usage_hours"),
            mask_seal_score = body.get("mask_seal_score"),
            events_per_hour = body.get("events_per_hour"),
            total_score     = body.get("total_score"),
            notes           = body.get("notes"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"row": row}


@app.get("/api/cpap/today")
def api_cpap_today(request: Request):
    """Return today's + last-night's log entries (if any). Used by the
    Daily Check-in CPAP card to pre-fill the form on re-open."""
    import cpap as _cpap
    session = _require_session(request)
    user_id = session["user_id"]
    today  = _user_local_today_iso(request)
    from datetime import date as _d, timedelta as _td
    try:
        yesterday = (_d.fromisoformat(today) - _td(days=1)).isoformat()
    except Exception:
        yesterday = today
    return {
        "today":     _cpap.get_day(user_id, today),
        "yesterday": _cpap.get_day(user_id, yesterday),
    }


@app.get("/api/cpap/adherence")
def api_cpap_adherence(request: Request):
    """30-day insurance-compliance snapshot: >=4h on >=75% of nights.
    Frontend renders a pill (green if compliant, amber if trending
    low, red if already non-compliant)."""
    import cpap as _cpap
    session = _require_session(request)
    user_id = session["user_id"]
    today   = _user_local_today_iso(request)
    return _cpap.adherence_snapshot(user_id, today)


# ── Proven For You — n-of-1 experiment loop ───────────────────────────────
#
# David 2026-07-23 (Fable competitive brief): closes the loop between a
# Daily Insight suggesting an experiment and a permanent evidence
# ledger. Also feeds Stack Efficacy with real causal-window data.

@app.post("/api/experiments/commit")
async def api_commit_experiment(request: Request):
    """Commit to a 7-day experiment. Body:
    { hypothesis, action, metric_type, insight_id? }.
    Baseline gets computed synchronously here so the user sees the
    active experiment immediately with its "day X of 7" progress
    bar starting."""
    import experiments as _exp
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        row = _exp.commit_experiment(
            user_id     = user_id,
            hypothesis  = (body.get("hypothesis") or "").strip(),
            action      = (body.get("action") or "").strip(),
            metric_type = (body.get("metric_type") or "").strip(),
            insight_id  = (body.get("insight_id") or None),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"row": row}


@app.get("/api/experiments/active")
def api_experiments_active(request: Request):
    """Currently-running experiments with progress hydration for the
    Scorecard card. Sorted newest-first. Opportunistically finalizes
    any experiments whose test window closed — no cron required
    because BackNine has no background scheduler. Silent-fail: if
    finalization errors, we still return the current active list."""
    import experiments as _exp
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        _exp.finalize_due_experiments(user_id=user_id)
    except Exception:
        log.exception("opportunistic finalize failed for %s", user_id)
    return {"experiments": _exp.get_active(user_id)}


@app.get("/api/experiments/ledger")
def api_experiments_ledger(request: Request, limit: int = 50):
    """The Proven For You ledger — completed experiments only, with
    delta + significance labels. Insufficient / abandoned entries are
    excluded because the ledger is a trust artifact, not a history log.
    Also opportunistically finalizes due experiments so a user opening
    the ledger sees their newest result even if they haven't touched
    the app in a while."""
    import experiments as _exp
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        _exp.finalize_due_experiments(user_id=user_id)
    except Exception:
        log.exception("opportunistic finalize failed for %s", user_id)
    return {"ledger": _exp.get_ledger(user_id, limit=limit)}


@app.get("/api/experiments/history")
def api_experiments_history(request: Request, limit: int = 100):
    """Full history for a hypothetical 'your experiments' view — all
    statuses. Not shown by default; users pull it if they want to see
    what didn't work."""
    import experiments as _exp
    session = _require_session(request)
    user_id = session["user_id"]
    return {"experiments": _exp.get_history(user_id, limit=limit)}


@app.post("/api/experiments/{experiment_id}/abandon")
def api_experiments_abandon(experiment_id: str, request: Request):
    """User pressed Stop early. Marks abandoned; no delta is computed
    (we won't publish a partial result to the ledger)."""
    import experiments as _exp
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        _exp.abandon_experiment(user_id, experiment_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "abandoned"}


@app.post("/api/experiments/{experiment_id}/note")
async def api_experiments_note(experiment_id: str, request: Request):
    """Save the user's reflection on a completed experiment. Body:
    { note }. Rendered on the ledger card next to the delta."""
    import experiments as _exp
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    note = (body.get("note") or "").strip()
    try:
        _exp.save_user_note(user_id, experiment_id, note)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "saved"}


@app.get("/api/nudges/today")
def api_nudges_today(request: Request):
    """One nudge per user per day, generated on demand by rule dispatch.
    Silent-null when nothing qualifies — the frontend just doesn't
    render the card."""
    import nudges as _nu
    session = _require_session(request)
    user_id = session["user_id"]
    n = _nu.today(user_id)
    return {"nudge": n}


@app.post("/api/nudges/{nudge_id}/dismiss")
def api_nudges_dismiss(nudge_id: str, request: Request):
    import nudges as _nu
    session = _require_session(request)
    _nu.dismiss(session["user_id"], nudge_id)
    return {"status": "dismissed"}


@app.post("/api/nudges/{nudge_id}/acted")
def api_nudges_acted(nudge_id: str, request: Request):
    import nudges as _nu
    session = _require_session(request)
    _nu.mark_acted(session["user_id"], nudge_id)
    return {"status": "acted"}


@app.get("/api/nutrition/vices")
def api_list_vices(request: Request, days: int = 30):
    """Recent vice logs. Used by the Nutrition tab and by insight
    correlation ('drinks 3+ nights/week → HRV -12%')."""
    session = _require_session(request)
    user_id = session["user_id"]
    sb = get_supabase()
    if not sb:
        return {"vices": []}
    try:
        cutoff = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
        res = (sb.table("nutrition_vices")
                 .select("*")
                 .eq("user_id", user_id)
                 .gte("date", cutoff)
                 .order("date", desc=True)
                 .limit(200).execute())
        return {"vices": res.data or []}
    except Exception:
        return {"vices": []}


@app.post("/api/nutrition/vices")
async def api_create_vice(request: Request):
    """Log a vice. Body: { vice_type, amount?, notes?, date? }."""
    _VICES = {"alcohol", "nicotine", "weed", "edibles", "processed", "sugar", "caffeine", "other"}
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    vt = (body.get("vice_type") or "").strip()
    if vt not in _VICES:
        raise HTTPException(status_code=400, detail=f"vice_type must be one of {sorted(_VICES)}")
    date = (body.get("date") or "").strip() or _user_local_today_iso(request)
    row = {
        "user_id":   user_id,
        "date":      date,
        "vice_type": vt,
        "amount":    (body.get("amount") or "").strip()[:80] or None,
        "notes":     (body.get("notes") or "").strip()[:400] or None,
    }
    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=500, detail="Supabase unavailable")
    try:
        res = sb.table("nutrition_vices").insert(row).execute()
        return {"vice": (res.data or [row])[0]}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/nutrition/vices/{vice_id}")
def api_delete_vice(request: Request, vice_id: str):
    session = _require_session(request)
    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=500, detail="Supabase unavailable")
    try:
        res = (sb.table("nutrition_vices").delete()
                 .eq("user_id", session["user_id"])
                 .eq("id", vice_id).execute())
        if not res.data:
            raise HTTPException(status_code=404, detail="Vice not found")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"status": "deleted"}


@app.get("/api/nutrition/hydration")
def api_get_hydration(request: Request, date: Optional[str] = None):
    """Hydration entries for a day (default today). Returns list + sum
    for the day so the UI can render both the running total and the
    log detail."""
    session = _require_session(request)
    user_id = session["user_id"]
    day = date if (date and _valid_ymd(date)) else _user_local_today_iso(request)
    sb = get_supabase()
    if not sb:
        return {"date": day, "entries": [], "total_oz": 0}
    try:
        res = (sb.table("hydration_log")
                 .select("*")
                 .eq("user_id", user_id)
                 .eq("date", day)
                 .order("created_at", desc=True).execute())
        rows = res.data or []
        total = round(sum(float(r.get("volume_oz") or 0) for r in rows), 1)
        return {"date": day, "entries": rows, "total_oz": total}
    except Exception:
        return {"date": day, "entries": [], "total_oz": 0}


@app.post("/api/nutrition/hydration")
async def api_log_hydration(request: Request):
    """Log a drink. Body: { volume_oz, source?, notes?, date? }.
    Source can be 'water' | 'coffee' | 'tea' | 'electrolyte' | 'other'.
    Only water/electrolyte count as hydration in later coaching — the
    rest are logged for full picture."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        oz = float(body.get("volume_oz"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="volume_oz required (number)")
    if not (0 < oz <= 200):
        raise HTTPException(status_code=400, detail="volume_oz must be between 0 and 200")
    date = (body.get("date") or "").strip() or _user_local_today_iso(request)
    row = {
        "user_id":   user_id,
        "date":      date,
        "volume_oz": round(oz, 1),
        "source":    (body.get("source") or "water").strip() or "water",
        "notes":     (body.get("notes") or "").strip()[:200] or None,
    }
    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=500, detail="Supabase unavailable")
    try:
        res = sb.table("hydration_log").insert(row).execute()
        return {"entry": (res.data or [row])[0]}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/nutrition/hydration/{entry_id}")
def api_delete_hydration(request: Request, entry_id: str):
    session = _require_session(request)
    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=500, detail="Supabase unavailable")
    try:
        res = (sb.table("hydration_log").delete()
                 .eq("user_id", session["user_id"])
                 .eq("id", entry_id).execute())
        if not res.data:
            raise HTTPException(status_code=404, detail="Entry not found")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"status": "deleted"}


@app.get("/api/wearables/oura/status")
def get_oura_status(request: Request):
    """Whether the user has explicitly paused Oura (Chris fix). Returns
    { paused: bool, paused_at: iso|null }. Cheap enough for every
    dashboard load."""
    session = _require_session(request)
    user_id = session["user_id"]
    sb = get_supabase()
    if not sb:
        return {"paused": False, "paused_at": None}
    try:
        res = (sb.table("profiles")
                 .select("oura_paused_at")
                 .eq("id", user_id)
                 .limit(1).execute())
        rows = res.data or []
        if not rows:
            return {"paused": False, "paused_at": None}
        pa = rows[0].get("oura_paused_at")
        return {"paused": bool(pa), "paused_at": pa}
    except Exception:
        return {"paused": False, "paused_at": None}


@app.post("/api/wearables/oura/pause")
def pause_oura(request: Request):
    """Mark Oura as intentionally paused. Nothing about the connection
    is severed (tokens stay valid) — we just stop nagging the user
    about the ring being out of date. Great for people taking a
    break from wearing it or transitioning to another tracker."""
    session = _require_session(request)
    user_id = session["user_id"]
    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=500, detail="Supabase unavailable")
    now = datetime.now(timezone.utc).isoformat()
    try:
        sb.table("profiles").upsert(
            {"id": user_id, "oura_paused_at": now},
            on_conflict="id",
        ).execute()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"paused": True, "paused_at": now}


@app.post("/api/wearables/oura/resume")
def resume_oura(request: Request):
    """Clear the paused flag — treat Oura as an active source again.
    Does nothing to the Oura connection itself; it's just the app's
    'stop suppressing freshness' switch."""
    session = _require_session(request)
    user_id = session["user_id"]
    sb = get_supabase()
    if not sb:
        raise HTTPException(status_code=500, detail="Supabase unavailable")
    try:
        sb.table("profiles").update({"oura_paused_at": None}).eq("id", user_id).execute()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"paused": False, "paused_at": None}


@app.post("/api/sleep/manual")
async def log_manual_sleep(request: Request):
    """Manual sleep entry for users whose device isn't on the direct
    integration list (Whoop, Garmin, Fitbit, Polar, etc.). Sleep hours
    + optional self-rated quality + optional device tag.

    Explicitly no HRV / RHR / sleep-score fields — those aren't
    comparable across devices (Whoop rMSSD, Oura lnRMSSD, etc.) and
    would poison the Longevity Score if we accepted them at face
    value. Same reason we don't ask for a "Whoop recovery score."

    Writes to device_readings (source='manual') so every downstream
    card (briefing, streak, Longevity Score's sleep component) picks
    it up. If a real device syncs the same night afterward, the
    device_readings resolver prefers the device reading over manual.

    Body: {
      hours:      float 0-14 (required),
      quality:    int 1-5     (optional, self-rated),
      device_tag: str         (optional, informational only),
      night_date: YYYY-MM-DD  (optional, defaults to user's yesterday),
    }
    """
    import device_readings as _dr
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}

    # Hours — the only required field.
    try:
        hours = float(body.get("hours"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="hours is required (number).")
    if not (0 < hours <= 14):
        raise HTTPException(status_code=400, detail="hours must be between 0 and 14.")

    # Quality is optional. If present, clamp to 1..5.
    quality_raw = body.get("quality")
    quality: Optional[int] = None
    if quality_raw is not None:
        try:
            q = int(quality_raw)
            if 1 <= q <= 5:
                quality = q
        except (TypeError, ValueError):
            pass

    # Device tag — informational only, no ranking impact.
    device_tag = str(body.get("device_tag") or "").strip()[:40] or None

    # Night date — the sleep row is keyed by the *wake* date (matching
    # Oura's convention). Defaults to the user's yesterday so a morning
    # entry lands on the correct day.
    night_date_raw = (body.get("night_date") or "").strip()
    if night_date_raw and _valid_ymd(night_date_raw):
        night_date = night_date_raw
    else:
        try:
            today_iso = _user_local_today_iso(request)
            night_date = (datetime.strptime(today_iso, "%Y-%m-%d").date()).isoformat()
        except Exception:
            night_date = _user_local_today_iso(request)

    metadata = {"device_tag": device_tag} if device_tag else {}

    try:
        _dr.upsert_reading(
            user_id=user_id, source="manual", metric="sleep_hours",
            date_str=night_date, value=round(hours, 2), unit="hours",
            metadata=metadata,
        )
        if quality is not None:
            _dr.upsert_reading(
                user_id=user_id, source="manual", metric="sleep_quality_self",
                date_str=night_date, value=quality, unit="1-5",
                metadata=metadata,
            )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Couldn't save: {exc}")

    return {
        "date":       night_date,
        "hours":      round(hours, 2),
        "quality":    quality,
        "device_tag": device_tag,
        "source":     "manual",
    }


@app.get("/api/visits")
def api_list_visits(request: Request, status: Optional[str] = None):
    """List this user's visits (newest first). Optional status filter."""
    import visits as _v
    session = _require_session(request)
    return {"visits": _v.list_visits(session["user_id"], status=status)}


@app.get("/api/visits/active")
def api_active_visit(request: Request):
    """The one visit worth showing on the Scorecard right now:
    upcoming within 14 days, or recently completed within 21 days."""
    import visits as _v
    session = _require_session(request)
    row = _v.get_active_visit(session["user_id"], _user_local_today_iso(request))
    if not row:
        return {}
    return {"visit": row, "prep_phase": _v.prep_phase(row, _user_local_today_iso(request))}


@app.post("/api/visits")
async def api_create_visit(request: Request):
    """Create a new upcoming visit. Body: { visit_date, provider_type, reason? }."""
    import visits as _v
    session = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    visit_date    = (body.get("visit_date") or "").strip()
    provider_type = (body.get("provider_type") or "primary_care").strip()
    reason        = (body.get("reason") or "").strip() or None
    try:
        row = _v.create_visit(session["user_id"], visit_date, provider_type, reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"visit": row}


@app.get("/api/visits/{visit_id}")
def api_get_visit(request: Request, visit_id: str):
    import visits as _v
    session = _require_session(request)
    row = _v.get_visit(session["user_id"], visit_id)
    if not row:
        raise HTTPException(status_code=404, detail="Visit not found")
    return {"visit": row}


@app.patch("/api/visits/{visit_id}")
async def api_update_visit(request: Request, visit_id: str):
    """Patch a visit — currently used for question edits, reason
    changes, and date reschedules."""
    import visits as _v
    session = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        row = _v.update_visit(session["user_id"], visit_id, **body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not row:
        raise HTTPException(status_code=404, detail="Visit not found")
    return {"visit": row}


@app.post("/api/visits/{visit_id}/generate-questions")
def api_generate_questions(request: Request, visit_id: str):
    """Generate (or regenerate) the AI question draft for this visit.
    Overwrites question_drafts unless the user has edited them — in
    which case we merge (preserve edited ones, replace the rest)."""
    import visits as _v
    import visit_questions as _vq
    session = _require_session(request)
    user_id = session["user_id"]
    visit   = _v.get_visit(user_id, visit_id)
    if not visit:
        raise HTTPException(status_code=404, detail="Visit not found")

    profile = _get_profile(user_id) or {}
    drafts  = _vq.generate(
        user_id,
        profile,
        visit.get("provider_type") or "primary_care",
        visit.get("reason"),
    )

    # Merge policy: keep any user_edited=True items from the existing
    # list, then top up with new drafts until we hit the max.
    existing = visit.get("question_drafts") or []
    kept = [q for q in existing if isinstance(q, dict) and q.get("user_edited")]
    seen_texts = { (q.get("text") or "").strip() for q in kept }
    merged = list(kept)
    for q in drafts:
        text = (q.get("text") or "").strip()
        if text and text not in seen_texts and len(merged) < 7:
            merged.append(q)
            seen_texts.add(text)

    updated = _v.update_visit(user_id, visit_id, question_drafts=merged)
    return {"visit": updated, "generated": drafts}


@app.post("/api/visits/{visit_id}/complete")
async def api_complete_visit(request: Request, visit_id: str):
    """Mark a visit complete. Body: { notes?, outcome_summary? }.
    Reuses existing lab OCR and med editor for the actual data
    changes — this endpoint just closes the visit and stores notes."""
    import visits as _v
    session = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    row = _v.complete_visit(
        session["user_id"], visit_id,
        notes=body.get("notes"),
        outcome=body.get("outcome_summary"),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Visit not found")
    return {"visit": row}


@app.post("/api/visits/{visit_id}/cancel")
def api_cancel_visit(request: Request, visit_id: str):
    import visits as _v
    session = _require_session(request)
    row = _v.cancel_visit(session["user_id"], visit_id)
    if not row:
        raise HTTPException(status_code=404, detail="Visit not found")
    return {"visit": row}


@app.delete("/api/visits/{visit_id}")
def api_delete_visit(request: Request, visit_id: str):
    import visits as _v
    session = _require_session(request)
    ok = _v.delete_visit(session["user_id"], visit_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Visit not found")
    return {"status": "deleted"}


@app.get("/api/onboarding/status")
def get_onboarding_status(request: Request):
    """Derived onboarding state — steps + dismissed_at + show flag.
    Cheap to poll on every dashboard load."""
    session = _require_session(request)
    return onb.status(session["user_id"])


@app.post("/api/onboarding/dismiss")
def post_onboarding_dismiss(request: Request):
    """Skip the welcome card permanently (stamps dismissed_at now)."""
    session = _require_session(request)
    ok = onb.dismiss(session["user_id"])
    if not ok:
        raise HTTPException(status_code=500, detail="Could not dismiss onboarding.")
    return {"status": "dismissed"}


@app.post("/api/labs/ocr")
async def ocr_lab_report(request: Request, file: UploadFile = File(...)):
    """Vision-first lab extraction. Accepts PDF or image; tries the
    free text-only regex parser first and only escalates to Claude
    Vision when the text path underdelivers (< 6 markers) or when the
    input is an image the text path can't read at all.

    Returns:
      {
        date:    "YYYY-MM-DD" | null,
        markers: [{key, value, unit, reference_range, confidence, raw_line}],
        method:  "text" | "vision" | "empty" | "unsupported",
        count:   int,
      }
    """
    _require_session(request)
    contents = await file.read()
    if len(contents) > 20 * 1024 * 1024:   # 20 MB safety cap
        raise HTTPException(status_code=413, detail="File too large (20 MB max).")
    result   = lbs_ocr.extract_from_bytes(contents, file.filename or "")
    # Frontend expects a date to prefill the entry form; if extraction
    # didn't yield one, fall back to today so the user doesn't stare at
    # an empty date field.
    if not result.get("date"):
        result["date"] = _user_local_today_iso(request)
    return result


# ── Challenges ────────────────────────────────────────────────────────────────

def _auto_sync_oura_steps(user_id: str, challenges: list) -> None:
    """
    For any active 'steps' challenge the user participates in, pull their
    daily step counts from the Oura cache and upsert into challenge_progress.
    Only fills days where Oura has data — leaves gaps for manual entry.
    Runs silently; never raises so it can't break the challenges endpoint.
    """
    try:
        steps_challenges = [
            c for c in challenges
            if c.get("type") == "steps" and c.get("is_active")
        ]
        if not steps_challenges:
            return

        # Pull up to 90 days of Oura cached data
        rm, slm, am, smm = oc.get_days(user_id, days=90)
        if not am:
            return

        for challenge in steps_challenges:
            cid        = challenge["id"]
            start_str  = challenge["start_date"]
            end_str    = challenge["end_date"]

            # Walk every date in the challenge window that Oura has steps for
            from datetime import date as _date, timedelta as _td
            from zoneinfo import ZoneInfo as _ZI
            from datetime import datetime as _dt
            cur = _date.fromisoformat(start_str)
            end = _date.fromisoformat(end_str)
            today_d = _dt.now(tz=_ZI("America/New_York")).date()

            while cur <= min(end, today_d):
                ds = cur.isoformat()
                steps = am.get(ds, {}).get("steps")
                if steps and steps > 0:
                    # Only write if Oura has a real value — don't overwrite manual entries
                    # with 0, and don't invent data for days Oura didn't record
                    try:
                        chl.log_progress(cid, float(steps), for_date=ds, user_id=user_id)
                    except Exception:
                        pass
                cur += _td(days=1)
    except Exception:
        pass  # Never surface errors from auto-sync


@app.get("/api/challenges/me")
def my_challenges(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    challenges = chl.list_my_challenges(user_id=user_id)
    # Auto-populate steps challenges from Oura cache before returning
    _auto_sync_oura_steps(user_id, challenges)
    # Re-fetch so the returned data reflects the auto-filled values
    challenges = chl.list_my_challenges(user_id=user_id)
    # Flag which ones the user has archived (ended competitions tucked away).
    archived = set(_get_profile(user_id).get("archived_challenges") or [])
    for c in challenges:
        c["archived"] = c.get("id") in archived
    return {"challenges": challenges, "user_id": user_id}


@app.post("/api/challenges/{challenge_id}/archive")
async def archive_challenge(challenge_id: str, request: Request):
    """Archive (or restore) a competition from the user's Compete list."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    archived = bool(body.get("archived", True))
    cid = challenge_id.upper()
    db = get_supabase()
    if not db:
        return {"ok": False, "archived_challenges": []}
    arr = list(_get_profile(user_id).get("archived_challenges") or [])
    if archived and cid not in arr:
        arr.append(cid)
    elif not archived:
        arr = [x for x in arr if x != cid]
    try:
        db.table("user_profiles").upsert(
            {"user_id": user_id, "archived_challenges": arr},
            on_conflict="user_id",
        ).execute()
        return {"ok": True, "archived_challenges": arr}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/challenges")
async def create_challenge(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    try:
        challenge = chl.create_challenge(
            name           = body["name"],
            challenge_type = body["type"],
            target         = float(body["target"]),
            duration_days  = int(body["duration_days"]),
            creator_name   = body["creator_name"],
            user_id        = user_id,
            custom_unit    = body.get("custom_unit"),
        )
        # Immediately backfill Oura steps for the full challenge window
        _auto_sync_oura_steps(user_id, [challenge])
        return chl.get_challenge(challenge["id"], user_id=user_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/challenges/join")
async def join_challenge(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    try:
        challenge = chl.join_challenge(
            challenge_id = body["challenge_id"],
            display_name = body["display_name"],
            user_id      = user_id,
        )
        # Backfill any Oura steps already recorded during this challenge window
        _auto_sync_oura_steps(user_id, [challenge])
        # Activity feed event — best-effort
        try:
            frd.record_event(
                user_id,
                "challenge_joined",
                {
                    "challenge_id":   challenge.get("id"),
                    "challenge_name": challenge.get("name"),
                },
                user_name=body.get("display_name") or _display_name_for(user_id),
            )
        except Exception:
            pass
        return chl.get_challenge(challenge["id"], user_id=user_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/challenges/{challenge_id}")
def get_challenge(challenge_id: str, request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        challenge = chl.get_challenge(challenge_id.upper(), user_id=user_id)
        # Auto-fill steps from Oura before returning
        _auto_sync_oura_steps(user_id, [challenge])
        return chl.get_challenge(challenge_id.upper(), user_id=user_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/challenges/{challenge_id}/progress")
async def log_challenge_progress(challenge_id: str, request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    try:
        return chl.log_progress(
            challenge_id = challenge_id.upper(),
            value        = float(body["value"]),
            for_date     = body.get("date"),
            user_id      = user_id,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/challenges/{challenge_id}/messages")
def get_challenge_messages(challenge_id: str, request: Request):
    _require_session(request)
    return {"messages": chl.get_messages(challenge_id.upper())}


@app.post("/api/challenges/{challenge_id}/messages")
async def post_challenge_message(challenge_id: str, request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    try:
        msg = chl.post_message(
            challenge_id  = challenge_id.upper(),
            user_id       = user_id,
            display_name  = str(body.get("display_name", "")).strip() or "Anonymous",
            text          = str(body.get("text", "")),
        )
        return msg
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── Current user ─────────────────────────────────────────────────────────────

@app.get("/api/me")
def get_me(request: Request):
    """Return the current user's identity and connected wearables."""
    session = _require_session(request)
    user_id = session["user_id"]
    has_oura = bool(session.get("access_token"))
    if not has_oura:
        db = get_supabase()
        if db:
            try:
                res = (
                    db.table("wearable_connections")
                    .select("provider")
                    .eq("user_id", user_id)
                    .execute()
                )
                providers = [r["provider"] for r in (res.data or [])]
                has_oura = "oura" in providers
            except Exception:
                pass
        # Fall back to oura_connections for text-typed user_ids —
        # wearable_connections' UUID column can't hold David's
        # `oura_6c-...` id. Without this the "Connect a tracker"
        # card kept nagging active Oura users. David 2026-08-06.
        if db and not has_oura:
            try:
                res2 = (
                    db.table("oura_connections")
                    .select("user_id")
                    .eq("user_id", user_id)
                    .limit(1)
                    .execute()
                )
                has_oura = bool(res2.data)
            except Exception:
                pass

    # Onboarding status — null onboarded_at means the user hasn't been
    # through the first-time flow yet.
    profile = _get_profile(user_id)
    needs_onboarding = not bool(profile.get("onboarded_at"))

    return {
        "user_id":          user_id,
        "email":            session.get("email"),
        "provider":         session.get("provider", "oura"),
        "has_oura":         has_oura,
        "needs_onboarding": needs_onboarding,
    }


@app.post("/api/me/complete-onboarding")
def complete_onboarding(request: Request):
    """Mark the user's onboarding as complete (sets onboarded_at = now)."""
    session = _require_session(request)
    user_id = session["user_id"]
    db = get_supabase()
    if not db:
        return {"ok": False}
    try:
        db.table("user_profiles").upsert(
            {
                "user_id":      user_id,
                "onboarded_at": datetime.now(tz=timezone.utc).isoformat(),
            },
            on_conflict="user_id",
        ).execute()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Gear (Picked For You dismissals) ──────────────────────────────────────────

@app.get("/api/gear/dismissed")
def get_dismissed_gear(request: Request):
    """Return gear item IDs the user has removed from their Scorecard picks."""
    session = _require_session(request)
    profile = _get_profile(session["user_id"])
    return {"dismissed": profile.get("dismissed_gear") or []}


@app.post("/api/gear/dismiss")
async def dismiss_gear(request: Request):
    """Hide a gear item from the user's Scorecard picks (it stays in the shop)."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    item_id = (body.get("item_id") or "").strip()
    if not item_id:
        raise HTTPException(status_code=400, detail="item_id is required")
    db = get_supabase()
    if not db:
        return {"ok": False, "dismissed": []}
    profile = _get_profile(user_id)
    dismissed = profile.get("dismissed_gear") or []
    if item_id not in dismissed:
        dismissed.append(item_id)
    try:
        db.table("user_profiles").upsert(
            {"user_id": user_id, "dismissed_gear": dismissed},
            on_conflict="user_id",
        ).execute()
        return {"ok": True, "dismissed": dismissed}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Gear reviews (communal) ───────────────────────────────────────────────────

@app.get("/api/gear/reviews/summary")
def gear_reviews_summary(request: Request):
    """Aggregate {item_id: {avg, count}} for all gear items — powers the shop grid."""
    _require_session(request)
    try:
        return {"summary": gr.summary()}
    except Exception:
        return {"summary": {}}


@app.get("/api/gear/{item_id}/reviews")
def list_gear_reviews(item_id: str, request: Request):
    session = _require_session(request)
    try:
        return {"reviews": gr.list_reviews(item_id, session["user_id"])}
    except Exception:
        return {"reviews": []}


@app.post("/api/gear/{item_id}/reviews")
async def post_gear_review(item_id: str, request: Request):
    session = _require_session(request)
    body = await request.json()
    try:
        return gr.upsert_review(session["user_id"], item_id, body.get("rating"), body.get("text") or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/gear/{item_id}/reviews")
def delete_gear_review(item_id: str, request: Request):
    session = _require_session(request)
    gr.delete_review(session["user_id"], item_id)
    return {"status": "deleted"}


@app.post("/api/gear/ask")
async def ask_gear_finder(request: Request):
    """Coach Al gear finder — recommend catalog items for the user's goal and,
    when the catalog falls short, give honest 'what to look for' guidance.
    The frontend sends the catalog so there's a single source of truth."""
    session = _require_session(request)
    body = await request.json()
    query = (body.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required")
    catalog = body.get("catalog") or []
    if not isinstance(catalog, list):
        catalog = []
    context = (body.get("context") or "").strip()[:500]
    try:
        result = gai.find_gear(query, catalog, context)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not run gear finder: {e}")

    # Log the search as a demand signal (best-effort — never breaks the finder).
    gd.log_search(
        session["user_id"],
        query,
        had_match=bool(result.get("picks")),
        pick_ids=[p.get("id") for p in result.get("picks", [])],
        suggestion_titles=[s.get("title") for s in result.get("suggestions", [])],
    )
    return result


@app.get("/api/gear/demand")
def gear_demand(request: Request):
    """Owner-only: aggregated 'what people are searching for' to guide catalog
    expansion. Gated to admin users (see _is_admin)."""
    session = _require_session(request)
    if not _is_admin(session):
        raise HTTPException(status_code=403, detail="Not authorized")
    return gd.top_demand()


# ── Progress ──────────────────────────────────────────────────────────────────

@app.get("/api/progress")
def get_progress(request: Request):
    """
    Return 30-day vs previous-30-day progress for all available metrics.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return prog.get_progress(user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Insights ──────────────────────────────────────────────────────────────────

@app.get("/api/insights")
def get_insights(request: Request, days: int = 60):
    """
    Return cross-source correlation insights for the current user.
    Requires a few weeks of overlapping data across Oura + nutrition + Apple Health.
    Runs with an 8-second wall-clock timeout so slow Supabase queries never
    leave the spinner running indefinitely.
    """
    import concurrent.futures
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(ins.get_insights, user_id, days)
            try:
                results = future.result(timeout=8)
            except concurrent.futures.TimeoutError:
                # Return empty list — frontend will show "not enough data" state
                return {"insights": [], "days_analyzed": days}
        return {"insights": results, "days_analyzed": days}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _insight_stat(d: dict) -> dict:
    """Compact evidence chip for the Weekly Insight card from a raw insight dict."""
    return {
        "title":         d.get("title"),
        "magnitude":     d.get("magnitude"),
        "unit":          d.get("unit"),
        "direction":     d.get("direction"),
        "n":             d.get("n"),
        "r":             d.get("r"),
        "group_a_label": d.get("group_a_label"),
        "group_a_avg":   d.get("group_a_avg"),
        "group_b_label": d.get("group_b_label"),
        "group_b_avg":   d.get("group_b_avg"),
    }


@app.get("/api/insight/weekly")
def get_weekly_insight(request: Request, refresh: bool = False):
    """Coach Al's Weekly Insight — the strongest data pattern this week + an experiment.

    Cache strategy: one row per (user_id, week_start) in public.weekly_insights,
    where week_start is the Monday (ET) of the current week. First call of the
    week runs the correlation engine, picks the strongest pattern, and generates
    a narrative via Claude Haiku; later calls return the cached row. ?refresh=1
    forces a regenerate (costs one Anthropic call).
    """
    import concurrent.futures

    session = _require_session(request)
    user_id = session["user_id"]

    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo  # type: ignore
    today_et   = datetime.now(tz=ZoneInfo("America/New_York")).date()
    week_start = (today_et - timedelta(days=today_et.weekday())).isoformat()  # Monday

    db = get_supabase()

    # Cache hit?
    if db and not refresh:
        try:
            cached = (
                db.table("weekly_insights")
                .select("headline, narrative, experiment, insight_id, source, generated_at")
                .eq("user_id", user_id)
                .eq("week_start", week_start)
                .execute()
            )
            if cached.data:
                row = cached.data[0]
                return {
                    "week_start":   week_start,
                    "headline":     row["headline"],
                    "narrative":    row["narrative"],
                    "experiment":   row.get("experiment") or "",
                    "insight_id":   row.get("insight_id"),
                    "stat":         _insight_stat(row.get("source") or {}),
                    "generated_at": row.get("generated_at"),
                    "cached":       True,
                    "has_data":     True,
                }
        except Exception:
            pass  # fall through to regenerate

    # Find the strongest pattern (engine already ranks by effect size).
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(ins.get_insights, user_id, 60)
            try:
                candidates = future.result(timeout=8)
            except concurrent.futures.TimeoutError:
                candidates = []
    except Exception:
        candidates = []

    if not candidates:
        # No-data / not-enough-data: friendly placeholder, no Claude call.
        return {
            "week_start": week_start,
            "headline":   "Your first weekly insight is on the way",
            "narrative":  (
                "Once you've logged a few weeks across sleep, activity, and nutrition, "
                "I'll surface the single strongest pattern in your data each week — "
                "and an experiment to test it. Keep logging and check back."
            ),
            "experiment": "",
            "insight_id": None,
            "stat":       None,
            "generated_at": None,
            "cached":     False,
            "has_data":   False,
        }

    strongest = candidates[0]
    profile = _get_profile(user_id)

    try:
        gen = wins.generate(strongest, profile)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"weekly insight generation failed: {e}")

    # Save to cache (best-effort).
    if db:
        try:
            db.table("weekly_insights").upsert(
                {
                    "user_id":    user_id,
                    "week_start": week_start,
                    "insight_id": strongest.get("id"),
                    "headline":   gen["headline"],
                    "narrative":  gen["narrative"],
                    "experiment": gen.get("experiment") or "",
                    "source":     strongest,
                },
                on_conflict="user_id,week_start",
            ).execute()
        except Exception:
            pass

    return {
        "week_start":   week_start,
        "headline":     gen["headline"],
        "narrative":    gen["narrative"],
        "experiment":   gen.get("experiment") or "",
        "insight_id":   strongest.get("id"),
        "stat":         _insight_stat(strongest),
        "generated_at": None,
        "cached":       False,
        "has_data":     True,
    }


# ── Profile ───────────────────────────────────────────────────────────────────

@app.get("/api/profile")
def get_profile(request: Request):
    session = _require_session(request)
    return _get_profile(session["user_id"])


def _sanitize_supplements(raw) -> list[dict]:
    """Normalize the supplements payload into a clean list of
    {name, dose, timing, time_of_day, notes}.

    Drops entries without a name, trims fields, caps the list at 30 items so a
    bad client can't dump a megabyte of JSON into a profile row.
    """
    if not isinstance(raw, list):
        return []
    valid_tod = {"morning", "midday", "evening", "anytime"}
    out: list[dict] = []
    for item in raw[:30]:
        if not isinstance(item, dict):
            continue
        name = (str(item.get("name") or "")).strip()[:80]
        if not name:
            continue
        tod = (str(item.get("time_of_day") or "")).strip().lower()
        row = {
            "name":   name,
            "dose":   (str(item.get("dose")   or "")).strip()[:40],
            "timing": (str(item.get("timing") or "")).strip()[:40],
            "notes":  (str(item.get("notes")  or "")).strip()[:200],
        }
        if tod in valid_tod:
            row["time_of_day"] = tod
        out.append(row)
    return out


# Peptides use the same shape as supplements but live in their own column.
# Kept as a distinct sanitize so we can diverge the rules later (e.g. larger
# notes for cycle info) without affecting supplements.
_sanitize_peptides = _sanitize_supplements

# Medications: same shape (name/dose/timing/notes). Lives in its own column so
# the Doctor's Report can keep Rx items visually separate from over-the-counter
# supplements and peptides — important for clinical conversations.
_sanitize_medications = _sanitize_supplements


def _sanitize_labs(raw) -> list[dict]:
    """Normalize the labs payload into a clean list of lab result entries.

    Shape: {name, value, unit, date (YYYY-MM-DD), reference_range, notes}.
    Stored as jsonb on user_profiles.labs. Value is kept as a string so we
    can preserve "<0.1" style values from lab reports without coercion.
    Drops items missing a name. Caps each field length defensively."""
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = (item.get("name") or "").strip()
        if not name:
            continue
        out.append({
            "name":            name[:80],
            "value":           (str(item.get("value")) if item.get("value") not in (None, "") else "").strip()[:40] or None,
            "unit":            (item.get("unit")            or "").strip()[:20] or None,
            "date":            (item.get("date")            or "").strip()[:10] or None,
            "reference_range": (item.get("reference_range") or "").strip()[:40] or None,
            "notes":           (item.get("notes")           or "").strip()[:200] or None,
        })
    return out


@app.post("/api/profile")
async def save_profile(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    allowed = {"name", "age", "biological_sex", "height_cm", "health_goals", "vo2_max", "birthdate", "supplements", "peptides", "medications", "training_level", "chronic_injuries", "family_history", "coach_voice", "baseline_reset_date", "baseline_reset_reason", "league_hold_until", "food_plan"}
    data = {k: v for k, v in body.items() if k in allowed}
    # Empty birthdate string clears it (Postgres date column rejects "").
    if "birthdate" in data and not data["birthdate"]:
        data["birthdate"] = None
    # Sanitize server-side so the DB only ever holds clean shapes.
    if "supplements" in data:
        data["supplements"] = _sanitize_supplements(data["supplements"])
    if "peptides" in data:
        data["peptides"] = _sanitize_peptides(data["peptides"])
    if "medications" in data:
        data["medications"] = _sanitize_medications(data["medications"])
    # Note: labs are not on the profile anymore — they're managed via the
    # /api/labs endpoints (Metrics tab) which write to a dedicated panel
    # table. The user_profiles.labs jsonb column is left in place as a
    # no-op for backwards compatibility.
    data["user_id"] = user_id

    # Snapshot the existing stack BEFORE the upsert so the stack-events
    # diff (Insight Phase 4) can detect adds/removes/dose-changes. We
    # read from _get_profile rather than re-querying because that helper
    # is already in this request's hot path.
    prior_profile = _get_profile(user_id) or {}

    try:
        db = get_supabase()
        db.table("user_profiles").upsert(data, on_conflict="user_id").execute()
        if "baseline_reset_date" in data:
            oc.invalidate_reset_cache(user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    # Diff the stack lists and record any add/remove/dose-change events
    # into stack_events. Powers the Stack Efficacy view. Best-effort —
    # failures here never block the profile save.
    try:
        stk.record_diff(user_id, prior_profile, data)
    except Exception:
        pass

    # If the display name was provided, fan it out to the denormalized name
    # columns on friendships and activity_events so existing data reflects
    # the user's chosen identity instead of "BackNine user". Best-effort —
    # the profile save itself already succeeded by this point.
    new_name = data.get("name")
    if new_name and isinstance(new_name, str) and new_name.strip():
        new_name = new_name.strip()
        try:
            db.table("friendships").update({"user_a_name": new_name}).eq("user_id_a", user_id).execute()
        except Exception:
            pass
        try:
            db.table("friendships").update({"user_b_name": new_name}).eq("user_id_b", user_id).execute()
        except Exception:
            pass
        try:
            db.table("activity_events").update({"user_name": new_name}).eq("user_id", user_id).execute()
        except Exception:
            pass

    return {"ok": True}


# ── Daily check-in (mood / energy) endpoints ──────────────────────────────────
# Helpers (_get_checkin, ALLOWED_MOODS) are defined near the top of the file
# above _resolve_oura_anchor; only the route registrations live here so the
# `app` instance is in scope by the time the decorators execute.

@app.get("/api/checkin/today")
def get_checkin_today(request: Request, date: Optional[str] = None):
    """Return today's mood if logged, plus yesterday's for context display.

    `date` is the client's LOCAL date (YYYY-MM-DD); we honor it so the mood
    persists for the user's whole day instead of rolling at server-ET midnight.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    if date and _valid_ymd(date):
        today = datetime.strptime(date, "%Y-%m-%d").date()
    else:
        try:
            from zoneinfo import ZoneInfo
        except ImportError:
            from backports.zoneinfo import ZoneInfo  # type: ignore
        today = datetime.now(tz=ZoneInfo("America/New_York")).date()
    yesterday = today - timedelta(days=1)
    return {
        "today":     _get_checkin(user_id, today.isoformat()),
        "yesterday": _get_checkin(user_id, yesterday.isoformat()),
    }


@app.post("/api/checkin")
async def save_checkin(request: Request):
    """Upsert today's mood. Body: { mood }. mood ∈ great|okay|tired|off."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    mood = (body.get("mood") or "").strip().lower()
    if mood not in ALLOWED_MOODS:
        raise HTTPException(
            status_code=400,
            detail=f"mood must be one of {sorted(ALLOWED_MOODS)}",
        )
    date_in = (body.get("date") or "").strip()
    if date_in and _valid_ymd(date_in):
        today_str = date_in
    else:
        try:
            from zoneinfo import ZoneInfo
        except ImportError:
            from backports.zoneinfo import ZoneInfo  # type: ignore
        today_str = datetime.now(tz=ZoneInfo("America/New_York")).date().isoformat()
    db = get_supabase()
    if not db:
        raise HTTPException(status_code=503, detail="storage unavailable")
    try:
        db.table("daily_checkins").upsert(
            {"user_id": user_id, "date": today_str, "mood": mood},
            on_conflict="user_id,date",
        ).execute()
        return {"ok": True, "mood": mood, "date": today_str}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Chat ───────────────────────────────────────────────────────────────────────

# Number of recent turns to send to Claude as conversation context.
# Matches the historic in-memory cap so token costs are predictable.
CHAT_HISTORY_LIMIT = 20


def _load_chat_history(user_id: str, limit: int = CHAT_HISTORY_LIMIT) -> list[dict]:
    """Load the most recent N chat turns for the user, oldest-first."""
    db = get_supabase()
    if not db:
        return []
    try:
        res = (
            db.table("chat_messages")
            .select("role, content")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        rows = res.data or []
        # rows are newest-first; reverse for chronological order
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
    except Exception:
        return []


def _save_chat_turn(user_id: str, role: str, content: str) -> None:
    """Persist a single chat turn. Best-effort — never raises."""
    db = get_supabase()
    if not db:
        return
    try:
        db.table("chat_messages").insert({
            "user_id": user_id,
            "role":    role,
            "content": content,
        }).execute()
    except Exception:
        pass


@app.get("/api/chat/history")
def get_chat_history(request: Request, limit: int = 50):
    """Return the user's recent chat turns, oldest-first (chronological)."""
    session = _require_session(request)
    user_id = session["user_id"]
    limit = max(1, min(limit, 200))
    return {"messages": _load_chat_history(user_id, limit=limit)}


@app.delete("/api/chat/history")
def clear_chat_history(request: Request):
    """Wipe all of the user's chat history. Used by 'clear conversation'."""
    session = _require_session(request)
    user_id = session["user_id"]
    db = get_supabase()
    if not db:
        return {"cleared": 0}
    try:
        db.table("chat_messages").delete().eq("user_id", user_id).execute()
        return {"cleared": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



def _briefing_change_gate(user_id: str, today_str: str) -> dict:
    """Server-side memory for 'notice, don't assign' (2026-11-23): the
    model was told to check its own past briefings and still gave bedtime
    advice and the Advisor pointer two mornings running. change_ok is False
    when yesterday's briefing floated a change; advisor_ok is False when
    Advisor was mentioned in the last seven days."""
    gate = {"change_ok": True, "advisor_ok": True}
    try:
        t = datetime.strptime(today_str, "%Y-%m-%d").date()
        res = (get_supabase().table("daily_briefings").select("date, narrative")
               .eq("user_id", user_id).gte("date", (t - timedelta(days=7)).isoformat())
               .lt("date", today_str).execute())
        yest = (t - timedelta(days=1)).isoformat()
        for r in (res.data or []):
            txt = r.get("narrative") or ""
            if "advisor" in txt.lower():
                gate["advisor_ok"] = False
            if str(r.get("date")) == yest and brf.floats_change(txt):
                gate["change_ok"] = False
    except Exception as exc:
        log.warning("briefing change gate failed: %r", exc)
    return gate


def _yesterday_load(am: dict, yest: str, steps) -> Optional[str]:
    """Was yesterday a light, usual or big day of movement — by steps
    against his own median, not by Oura's activity score. 2026-11-21: the
    briefing said "yesterday's 99 activity score barely made a dent" about
    a 3,982-step day; Oura's score rewards balance, so a rest day can score
    99. The model must not read that score as effort."""
    try:
        import statistics as _st
        prior = [(am.get(d) or {}).get("steps") for d in sorted(am.keys(), reverse=True) if d < yest][:14]
        prior = [float(v) for v in prior if v]
        if not steps or len(prior) < 5:
            return None
        ratio = float(steps) / _st.median(prior)
        return "light" if ratio < 0.6 else "big" if ratio > 1.3 else "usual"
    except Exception:
        return None


def _briefing_inputs(t_sm: dict, t_sl: dict, t_rdy: dict) -> dict:
    """Fingerprint of what a briefing was written from (2026-11-14)."""
    return {
        "sleep_total": int(t_sm.get("total") or 0),
        "hrv":         t_sm.get("hrv"),
        "sleep_score": t_sl.get("score"),
        "readiness":   t_rdy.get("score"),
    }


def _briefing_inputs_changed(old: dict, new: dict) -> Optional[str]:
    """Why the cached briefing no longer matches the night, or None.
    David 2026-11-14: Oura published a 5.2 h session at 3:56 AM when he
    woke briefly; he went back to sleep, the briefing was written at
    7:37 AM from that partial night ("your shortest, HRV the lowest of
    the week") ten minutes before the full 8.1 h / sleep score 92
    arrived. A briefing is only as good as the night it read."""
    if not old:
        return None
    o, n = int(old.get("sleep_total") or 0), int(new.get("sleep_total") or 0)
    if n and abs(n - o) >= 20 * 60:
        return f"sleep total {o//60}→{n//60} min"
    if new.get("sleep_score") and not old.get("sleep_score"):
        return "sleep score arrived"
    if new.get("sleep_score") and old.get("sleep_score") and abs(new["sleep_score"] - old["sleep_score"]) >= 4:
        return f"sleep score {old['sleep_score']}→{new['sleep_score']}"
    if new.get("hrv") and old.get("hrv") and abs(float(new["hrv"]) - float(old["hrv"])) >= 5:
        return f"hrv {old['hrv']}→{new['hrv']}"
    return None


def _briefing_wins(today_str: str, rm: dict, slm: dict, am: dict, smm: dict, yest: str) -> list[str]:
    """True, checkable good news, ranked — computed so Coach Al can open
    with a win instead of hunting for a problem (David 2026-11-14: "they
    are incorrect and negative and just don't inspire"). Each line is a
    fact the model may state as written."""
    wins: list[tuple[int, str]] = []
    def _rank(series: dict, key: str, day: str, days: int):
        vals = [(d, (series.get(d) or {}).get(key)) for d in sorted(series.keys(), reverse=True)[:days]]
        vals = [(d, v) for d, v in vals if v]
        cur = (series.get(day) or {}).get(key)
        if not cur or len(vals) < 5:
            return None, None, len(vals)
        better = sum(1 for _d, v in vals if v > cur)
        return cur, better + 1, len(vals)
    cur, rank, n = _rank(slm, "score", today_str, 30)
    if cur and rank == 1:
        wins.append((100, f"Sleep score {cur} — their best in the last {n} nights."))
    elif cur and rank and rank <= 3 and cur >= 85:
        wins.append((80, f"Sleep score {cur} — top three of the last {n} nights."))
    elif cur and cur >= 85:
        wins.append((55, f"Sleep score {cur} — a strong night."))
    cur, rank, n = _rank(rm, "score", today_str, 30)
    if cur and rank == 1:
        wins.append((90, f"Readiness {cur} — their best in the last {n} days."))
    elif cur and cur >= 85:
        wins.append((50, f"Readiness {cur} — solidly in the green."))
    cur, rank, n = _rank(smm, "hrv", today_str, 30)
    if cur and rank and rank <= 2:
        wins.append((85, f"HRV {cur} — {'the best' if rank == 1 else 'second best'} of the last {n} nights."))
    tot = (smm.get(today_str) or {}).get("total")
    if tot and tot >= 7.5 * 3600:
        streak = 0
        for d in sorted(smm.keys(), reverse=True):
            if d > today_str: continue
            if ((smm.get(d) or {}).get("total") or 0) >= 7 * 3600: streak += 1
            else: break
        if streak >= 3:
            wins.append((75, f"{streak} nights in a row of seven hours or more."))
        else:
            wins.append((45, f"A full night: {round(tot/3600, 1)} hours."))
    cur, rank, n = _rank(am, "steps", yest, 14)
    if cur and rank == 1:
        wins.append((70, f"Yesterday's {round(cur, -2):,} steps was their biggest day in two weeks."))
    elif cur and cur >= 10000:
        wins.append((40, f"Yesterday cleared ten thousand steps ({round(cur, -2):,})."))
    act_days = sum(1 for d in sorted(am.keys(), reverse=True)[1:8] if ((am.get(d) or {}).get("active_cal") or 0) >= 300)
    if act_days >= 6:
        wins.append((60, f"Active {act_days} of the last 7 days."))
    wins.sort(key=lambda w: -w[0])
    return [w for _s, w in wins[:4]]


def _sleep_week_facts(smm: dict, recent_days: list) -> dict:
    """Precomputed sleep facts for Coach Al (2026-11-08): the briefing said
    "you went out between 9:30 and 10:15 most nights" and "nine hours is
    rare for you" in a week with bedtimes from 6:56 to 10:57 PM and three
    nights over 8.5 h. The model does no arithmetic — it gets these."""
    out: dict = {}
    beds = []
    longs = shorts = 0
    for d in recent_days:
        sm = smm.get(d) or {}
        tot = sm.get("total")
        if tot:
            h = tot / 3600
            if h >= 8.5: longs += 1
            if h < 6.0:  shorts += 1
        bs = sm.get("bedtime_start")
        if bs and len(str(bs)) >= 16:
            try:
                hh, mm = int(str(bs)[11:13]), int(str(bs)[14:16])
                mins = hh * 60 + mm
                if mins < 12 * 60: mins += 24 * 60      # after midnight → same night
                beds.append(mins)
            except Exception:
                pass
    def _clock(m):
        m %= 24 * 60
        hh, mm = divmod(m, 60)
        ap = "AM" if hh < 12 else "PM"
        hh12 = hh % 12 or 12
        return f"{hh12}:{mm:02d} {ap}"
    if beds:
        out["bedtime_earliest"] = _clock(min(beds))
        out["bedtime_latest"]   = _clock(max(beds))
        out["bedtime_typical"]  = _clock(sorted(beds)[len(beds)//2])
        out["bedtime_range_min"] = max(beds) - min(beds)
    out["nights"] = len([d for d in recent_days if (smm.get(d) or {}).get("total")])
    out["long_nights"]  = longs
    out["short_nights"] = shorts
    return out


@app.post("/api/chat")
async def health_chat(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    message = body.get("message", "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="message is required")
    # The backend is now the source of truth for conversation history.
    # We load the most recent turns from the DB and ignore any client-supplied
    # `history` field (kept here only for response shape compatibility).
    history = _load_chat_history(user_id)

    # Build health context from cached Oura data
    try:
        rm, slm, am, smm = oc.get_days(user_id, days=30)
    except Exception:
        rm, slm, am, smm = {}, {}, {}, {}

    # Timezone-safe anchor + smm with bedtime/AH fallbacks. Without this we
    # were reading server-UTC dates and missing the bedtime-keyed sleep row,
    # which is how the briefing ended up showing 5.8h when Oura had 8h+.
    _anchor, t_rdy, t_sl, t_act, t_sm = _resolve_oura_anchor(user_id, rm, slm, am, smm)

    # 7-day averages
    recent_days = sorted(smm.keys(), reverse=True)[:7]
    hrv_vals  = [smm[d]["hrv"]   for d in recent_days if smm[d].get("hrv")]
    sleep_vals = [smm[d]["total"] for d in recent_days if smm[d].get("total")]
    rdy_vals  = [rm[d]["score"]  for d in sorted(rm.keys(), reverse=True)[:7] if rm.get(d, {}).get("score")]

    hrv_avg = round(sum(hrv_vals) / len(hrv_vals)) if hrv_vals else None
    hrv_prev = (sum(hrv_vals[len(hrv_vals)//2:]) / max(1, len(hrv_vals[len(hrv_vals)//2:]))) if len(hrv_vals) >= 4 else None
    hrv_direction = (
        "rising" if hrv_avg and hrv_prev and hrv_avg > hrv_prev + 1
        else "falling" if hrv_avg and hrv_prev and hrv_avg < hrv_prev - 1
        else "stable"
    )

    # AH data for extra context
    try:
        ah_sum = ah.get_summary(user_id, days=30)
        ah_recent = ah_sum.get("most_recent", {})
    except Exception:
        ah_recent = {}

    health_context = {
        "today": {
            "readiness_score":     t_rdy.get("score"),
            "sleep_score":         t_sl.get("score"),
            "hrv":                 t_sm.get("hrv"),
            "rhr":                 t_sm.get("rhr"),
            "activity_score":      t_act.get("score"),
            "steps":               t_act.get("steps"),
            "sleep_hours":         round(t_sm["total"] / 3600, 1) if t_sm.get("total") else None,
            "body_fat_percentage": ah_recent.get("body_fat_percentage"),
            "vo2_max":             ah_recent.get("vo2_max"),
        },
        "seven_day": {
            "hrv_avg":       hrv_avg,
            "hrv_direction": hrv_direction,
            "sleep_avg":     round(sum(sleep_vals) / len(sleep_vals) / 3600, 1) if sleep_vals else None,
            "readiness_avg": round(sum(rdy_vals) / len(rdy_vals)) if rdy_vals else None,
            "sleep_facts":   _sleep_week_facts(smm, recent_days),
        },
        "coaching": {
            "short_term": "; ".join(
                f"{i.get('icon','')} {i.get('label','')}: {i.get('text','')}"
                for i in (generate_coaching(rm, slm, am, smm).get("short") or [])
            ),
        },
    }

    # Device-local "today" (sent by the client) so today's macros anchor to the
    # user's date, not the server's UTC date. Falls back to ET if absent.
    today_local = body.get("date") or _et_today()

    # Make chat aware of the user's active goal so "how am I doing?" lands in
    # context. Best-effort — never block a chat reply on it.
    try:
        health_context["active_goal"] = gl.get_active_goal(user_id, today_local)
    except Exception:
        health_context["active_goal"] = None

    # Nutrition (today's macros vs targets) + body composition (logged weigh-ins)
    # so Coach Al can answer "how are my macros?" / "how's my weight trending?".
    # Best-effort. We also prefer the user's LOGGED body-fat over Apple Health's,
    # since the manual InBody reading is what they entered and trust.
    try:
        _snap = nutr.coach_snapshot(user_id, today_local)
        health_context["nutrition"] = _snap.get("nutrition")
        health_context["body"] = _snap.get("body")
        _bf = (_snap.get("body") or {}).get("body_fat_pct")
        if _bf is not None:
            health_context["today"]["body_fat_percentage"] = _bf
    except Exception:
        health_context["nutrition"] = None
        health_context["body"] = None

    profile = _get_profile(user_id)

    # ── Coach Al's three on-screen cards (Today's Workout / Today's Plate /
    # Tonight's Sleep) — so when the user asks "should I lift today?" or
    # "why am I going to bed at 10?", Coach Al sees the same numbers the
    # user is staring at on the card. Each is best-effort; missing sections
    # just don't render in the system prompt.
    try:
        health_context["todays_workout"] = tw.get_or_generate(user_id, profile or {}, today_local)
    except Exception:
        health_context["todays_workout"] = None

    try:
        # Reuse the consumed totals + settings already pulled by the snapshot
        # call above so we don't double-query nutrition_meals just for the
        # pace check. Fall back to fetching fresh if the snapshot path failed.
        _settings = nutr.get_settings(user_id)
        _meals_today = nutr.get_meals(today_local, user_id)
        _consumed = {
            "calories": sum(m["calories"] for m in _meals_today),
            "protein":  sum(m["protein"]  for m in _meals_today),
            "carbs":    sum(m["carbs"]    for m in _meals_today),
            "fat":      sum(m["fat"]      for m in _meals_today),
        }
        health_context["todays_plate"] = nut_extras.build_payload(
            user_id, today_local, _consumed, _settings, body.get("local_now"),
        )
    except Exception:
        health_context["todays_plate"] = None

    try:
        health_context["tonights_sleep"] = ts.build_payload(user_id, today_local)
    except Exception:
        health_context["tonights_sleep"] = None

    # Recent training load (weekly volume sparkline + deload flag + muscle
    # balance gaps) — gives Coach Al one-step access to recovery context
    # when the user asks "am I overdoing it?" or "what should I lift?".
    try:
        health_context["training_load"] = tload.build_payload(user_id)
    except Exception:
        health_context["training_load"] = None

    # Today's Oura lifestyle tags (sauna, alcohol, caffeine, etc.) +
    # tag correlations so Coach Al can connect dots like
    # "your last 3 alcohol nights all had sleep efficiency under 75%".
    try:
        health_context["oura_tags_today"] = otags.today_tags(user_id, today_local)
    except Exception:
        health_context["oura_tags_today"] = []
    try:
        health_context["oura_tag_correlations"] = otags.correlate_tags(user_id, days=60)
    except Exception:
        health_context["oura_tag_correlations"] = None

    # Private reflection journal — last 5 days of entries the user wrote
    # to themselves. Coach Al sees these to spot qualitative + quantitative
    # patterns ("you wrote about work stress for 3 of the last 5 days; sleep
    # efficiency averaged 76% on those nights vs 83% otherwise"). System
    # prompt enforces the privacy contract — entries never repeated outside
    # this chat.
    try:
        health_context["journal_recent"] = jrnl.list_recent(user_id, days=5, limit=5)
    except Exception:
        health_context["journal_recent"] = []

    # Persistent Coach Al memory — user-authored facts (injuries,
    # preferences, goals) that must carry across every conversation.
    # This is the Sonar-parity feature that keeps Coach Al from feeling
    # like a goldfish that re-reads the dashboard every turn.
    try:
        health_context["coach_memory"] = cmem.get_active_memories_for_chat(user_id, limit=40)
    except Exception:
        health_context["coach_memory"] = []

    # Data-freshness advisory — the piece the briefing was missing when
    # it hallucinated "should show up in an hour or two" 9 days after
    # the last sync. Coach Al now sees explicit staleness state and has
    # a hard rule in his system prompt about acknowledging + adapting.
    try:
        health_context["freshness_advisory"] = freshness.build_freshness_advisory(user_id)
    except Exception:
        health_context["freshness_advisory"] = None

    # Fable Round 2 #3/#4 — shared AI context service. Adds clinical
    # escalation flags, active goal, recent insights, weekly recap,
    # and data-quality flags so chat can reference the same things
    # the dashboard is already showing. merge_into preserves any keys
    # already set above (e.g. freshness_advisory).
    try:
        import ai_context as _aic
        _aic.merge_into(health_context, user_id, profile)
    except Exception:
        pass

    try:
        reply = ch.chat(message, health_context, profile, history)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    # Persist both turns. Save the user message FIRST so order_by created_at
    # preserves the natural sequence even with millisecond-fast inserts.
    _save_chat_turn(user_id, "user",      message)
    _save_chat_turn(user_id, "assistant", reply)
    return {"reply": reply}


# ── Morning Briefing ──────────────────────────────────────────────────────────

@app.post("/api/coach/react")
async def coach_react(request: Request):
    """One-line Coach Al reaction to a user action. Best-effort: never 500.

    Body: { action: "meal_logged" | "workout_logged" | "weight_logged",
            details: { ... action-specific ... } }
    Returns: { text: string | null }   ← null if generation failed or no key
    """
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    action  = (body.get("action") or "").strip()
    details = body.get("details") or {}
    profile = _get_profile(user_id) or {}
    try:
        goal = gl.get_active_with_pace(user_id)
    except Exception:
        goal = None
    try:
        import coach_reactions as cr
        text = cr.generate_reaction(action, details, profile, goal)
    except Exception:
        text = None
    return {"text": text}


_BRIEFING_MEMO: dict = {}   # (user_id, date) → last narrative or failure, in-process (2026-12-02)


@app.get("/api/briefing/today")
async def get_morning_briefing(request: Request, refresh: bool = False, date: Optional[str] = None, allow_no_sleep: bool = False):
    """Return today's Coach Al morning briefing for the current user.

    Cache strategy: one row per (user_id, date) in public.daily_briefings.
    First call of the day generates the narrative via Claude Haiku and saves it;
    subsequent calls return the cached row. Pass ?refresh=1 to force a regenerate
    (rate-limit responsibly client-side; this costs an Anthropic call).
    """
    session = _require_session(request)
    user_id = session["user_id"]

    # "Today" follows the user's device (the client passes its LOCAL date), so the
    # cache key and the app-streak count match the day the user is actually living
    # — not the server's ET/UTC clock. Falls back to ET when no date is supplied.
    if date and _valid_ymd(date):
        today_str = date
    else:
        try:
            from zoneinfo import ZoneInfo
        except ImportError:
            from backports.zoneinfo import ZoneInfo  # type: ignore
        today_str = datetime.now(tz=ZoneInfo("America/New_York")).date().isoformat()

    db = get_supabase()
    _auto_regen_count = 0

    # Cache hit?
    if db and not refresh:
        try:
            cached = (
                db.table("daily_briefings")
                .select("narrative, prediction_streak, prediction_accuracy, generated_at, inputs")
                .eq("user_id", user_id)
                .eq("date", today_str)
                .execute()
            )
            _stale_why = None
            if cached.data:
                # Has the night changed since this was written? (memoised read)
                try:
                    _c_in = cached.data[0].get("inputs") or {}
                    _n_rm, _n_slm, _n_am, _n_smm = await asyncio.to_thread(oc.get_days, user_id, 3)
                    _now_in = _briefing_inputs(_n_smm.get(today_str) or {}, _n_slm.get(today_str) or {}, _n_rm.get(today_str) or {})
                    if int(_c_in.get("regen") or 0) < 2:
                        _stale_why = _briefing_inputs_changed(_c_in, _now_in)
                    if _stale_why:
                        _auto_regen_count = int(_c_in.get("regen") or 0) + 1
                        log.info("briefing: night changed since written for %s (%s) — regenerating", user_id[:12], _stale_why)
                except Exception:
                    _stale_why = None
            if cached.data and not _stale_why:
                row = cached.data[0]
                # Layer 2 (David 2026-07-27): even on cache hits, compute
                # today's type label so the badge is consistent. The
                # narrative was already written for the type it was
                # generated under; the label just reflects that.
                cached_type = "default"
                cached_label = "Today's briefing"
                try:
                    import briefing_types as _bt
                    _td = datetime.strptime(today_str, "%Y-%m-%d").date()
                    cached_type, _ = _bt.pick_type(user_id, _td)
                    cached_label = _bt.label_for(cached_type)
                except Exception:
                    pass
                return {
                    "date":                today_str,
                    "narrative":           row["narrative"],
                    "prediction_streak":   row.get("prediction_streak"),
                    "prediction_accuracy": row.get("prediction_accuracy"),
                    "generated_at":        row.get("generated_at"),
                    "cached":              True,
                    "app_streak":          _compute_app_streak(user_id, today_str),
                    "has_data":            True,
                    "sleep_status":        "ok",
                    "briefing_type":       cached_type,
                    "briefing_type_label": cached_label,
                }
        except Exception:
            pass  # fall through to regenerate

    # Build health context — same shape as /api/chat
    try:
        rm, slm, am, smm = oc.get_days(user_id, days=30)
    except Exception:
        rm, slm, am, smm = {}, {}, {}, {}

    # Last night's sleep is keyed to the wake date = the user's LOCAL today. If
    # it's not in our cache yet, try a live pull — Oura may have just finished
    # processing — so we don't fall back to an older night.
    # ALWAYS pull live before writing (2026-11-14): the cache can hold a
    # partial night — a session Oura published when he woke at 4 AM — and
    # "has a total" is not the same as "is last night". 15 s cap; on any
    # failure we write from the cache as before.
    if True:
        try:
            access_token, _ = await _ensure_valid_token(session)
            raw = await asyncio.wait_for(fetch_all(access_token, days=14), timeout=15)
            l_rm, l_slm, l_am, l_smm = parse_oura_data(raw)
            if l_rm or l_slm or l_am or l_smm:
                # Merge over the 30-day cache (live wins for the days it has).
                rm, slm, am, smm = {**rm, **l_rm}, {**slm, **l_slm}, {**am, **l_am}, {**smm, **l_smm}
                try:
                    await asyncio.to_thread(oc.store_days, user_id, l_rm, l_slm, l_am, l_smm)
                except Exception:
                    pass
                try:
                    import baseline as _bl
                    smm = _bl.apply_discontinuity(smm, oc.reset_date_for(user_id))
                except Exception:
                    pass
        except Exception:
            pass

    # Anchor STRICTLY to last night (wake date = local today). We never substitute
    # an older night as "today" — that mislabels stale data and is exactly what
    # made the briefing quote 5.3h when last night was 6h44m. Apple Health fills
    # in the sleep model when Oura hasn't synced but AH has.
    t_rdy = rm.get(today_str, {}) or {}
    t_sl  = slm.get(today_str, {}) or {}
    t_act = am.get(today_str, {}) or {}
    t_sm  = smm.get(today_str, {}) or {}
    # Oura wins (doctrine #175; David 2026-09-26): for an Oura user, NEVER
    # borrow last night's sleep from Apple Health when the Oura session
    # detail is simply late. Apple Health carries Oura's own re-written
    # records plus iPhone/Watch spans and told Coach Al "10.6 hours" on
    # a 6-hour night. The AH fallback is for users with no Oura at all.
    # "Oura user" must NOT depend on the session carrying a token — since
    # the multi-device token fix (2026-09-20) a web session may hold no
    # access_token while the dashboard reads tokens from the central
    # store. That gap let the 10.6h briefing regenerate after the first
    # fix deployed. Any Oura sleep/readiness rows in the 30-day cache
    # window make you an Oura user for this purpose.
    _is_oura_user = bool(session.get("access_token")) or bool(rm) or bool(smm)
    if not t_sm.get("total") and not _is_oura_user:
        try:
            ah_day = ah.get_day(user_id, today_str)
            if ah_day and (ah_day.get("sleep_hours") or ah_day.get("hrv")):
                sh  = ah_day.get("sleep_hours") or 0
                sdh = ah_day.get("sleep_deep_hours") or 0
                srh = ah_day.get("sleep_rem_hours") or 0
                t_sm = {
                    "total":   int(sh  * 3600) if sh  else None,
                    "deep":    int(sdh * 3600) if sdh else None,
                    "rem":     int(srh * 3600) if srh else None,
                    "hrv":     ah_day.get("hrv"),
                    "rhr":     ah_day.get("resting_hr"),
                    "_source": "apple_health",
                }
        except Exception:
            pass

    # Activity for the BRIEFING narrative is YESTERDAY's completed day, not
    # today's intra-day total. Oura's sleep score and readiness are last-night
    # keyed (complete by morning), but activity is calendar-day keyed and just
    # starts accumulating — first thing in the morning today's activity_score
    # is near-zero, which felt 'off' next to the synced sleep/readiness numbers.
    # Yesterday is the right "what your body did" frame for a morning recap.
    try:
        _yest = (datetime.strptime(today_str, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
    except Exception:
        _yest = today_str
    y_act = am.get(_yest, {}) or {}
    # Apple Health fallback for yesterday's activity — so AH-only users (no Oura)
    # still get their step count in the morning briefing instead of a silent
    # blank. Oura provides an activity score; AH provides only raw quantities,
    # so activity_score stays None and the prompt naturally omits it.
    if not y_act.get("steps"):
        try:
            ah_y = ah.get_day(user_id, _yest)
            if ah_y and ah_y.get("steps"):
                y_act = {
                    **y_act,
                    "steps": ah_y.get("steps"),
                    "active_cal": ah_y.get("active_calories"),
                }
        except Exception:
            pass

    # Only hold for "syncing" when TODAY has essentially no signal yet. Readiness
    # and the sleep SCORE usually land before the detailed sleep session (duration
    # /HRV), so if we have any of today's numbers we write a real briefing now and
    # simply omit whatever hasn't synced — far better than a barren "syncing" wall.
    # We still never quote an OLDER night, because everything here is anchored to
    # today_str. "Syncing" is reserved for the genuine "nothing for today" case
    # (e.g. opened minutes after waking before Oura processed anything) for a user
    # who normally syncs. `allow_no_sleep` is the manual override.
    today_has_signal = bool(
        t_rdy.get("score") or t_sl.get("score") or t_act.get("score") or t_sm.get("total")
    )
    _recent_keys = sorted(set(list(rm.keys()) + list(smm.keys())), reverse=True)[:4]
    recent_signal = any((rm.get(d, {}).get("score") or smm.get(d, {}).get("total")) for d in _recent_keys)
    if recent_signal and not today_has_signal and not allow_no_sleep:
        return {
            "date":                today_str,
            "narrative":           "",
            "sleep_status":        "pending",
            "prediction_streak":   None,
            "prediction_accuracy": None,
            "generated_at":        None,
            "cached":              False,
            "app_streak":          _compute_app_streak(user_id, today_str),
            "has_data":            True,
        }

    # Partial-night guard (2026-11-14): a session much shorter than his usual
    # with NO sleep score yet is almost always a night still in progress or
    # not fully synced (Oura scores the night once it's whole). Don't write
    # about its length or HRV — treat the detail as not in yet.
    _night_provisional = False
    try:
        _prior = [smm[d]["total"] for d in sorted(smm.keys(), reverse=True) if d != today_str and (smm.get(d) or {}).get("total")][:7]
        if t_sm.get("total") and not t_sl.get("score") and len(_prior) >= 3 \
           and t_sm["total"] < 0.8 * (sum(_prior) / len(_prior)):
            log.info("briefing: partial night for %s (%.1f h, no sleep score) — holding sleep detail", user_id[:12], t_sm["total"] / 3600)
            _night_provisional = True
            t_sm = {}
    except Exception:
        pass

    recent_days = sorted(smm.keys(), reverse=True)[:7]
    hrv_vals   = [smm[d]["hrv"]   for d in recent_days if smm[d].get("hrv")]
    sleep_vals = [smm[d]["total"] for d in recent_days if smm[d].get("total")]
    rdy_vals   = [rm[d]["score"]  for d in sorted(rm.keys(), reverse=True)[:7] if rm.get(d, {}).get("score")]

    hrv_avg  = round(sum(hrv_vals) / len(hrv_vals)) if hrv_vals else None
    hrv_prev = (sum(hrv_vals[len(hrv_vals)//2:]) / max(1, len(hrv_vals[len(hrv_vals)//2:]))) if len(hrv_vals) >= 4 else None
    hrv_direction = (
        "rising"  if hrv_avg and hrv_prev and hrv_avg > hrv_prev + 1
        else "falling" if hrv_avg and hrv_prev and hrv_avg < hrv_prev - 1
        else "stable"
    )

    try:
        ah_sum = ah.get_summary(user_id, days=30)
        ah_today = (ah_sum.get("today") or {})
    except Exception:
        ah_today = {}

    # Short-term coaching items as a one-line summary
    try:
        short_items = generate_coaching(rm, slm, am, smm).get("short") or []
        short_text = "; ".join(
            f"{i.get('icon','')} {i.get('label','')}: {i.get('text','')}"
            for i in short_items
        )
    except Exception:
        short_text = ""

    # "Vs usual" (David 2026-10-21: the briefing called 5.2 h "less than
    # half your usual" when usual was 7.3 h — the model did its own
    # arithmetic and inflated it). Compute the comparisons HERE, against
    # the 7 nights BEFORE last night, and hand the model the percentages.
    def _vs_usual(key: str, scale: float = 1.0):
        prior = [smm[d][key] for d in sorted(smm.keys(), reverse=True) if d != today_str and smm[d].get(key)][:7]
        cur = t_sm.get(key)
        if not cur or len(prior) < 3:
            return None
        avg = sum(prior) / len(prior)
        if avg <= 0:
            return None
        pct = round(100 * (cur - avg) / avg)
        return {"last_night": round(cur * scale, 1), "usual": round(avg * scale, 1), "pct": pct}
    _vs = {
        "sleep_hours": _vs_usual("total", 1 / 3600),
        "deep_min":    _vs_usual("deep", 1 / 60),
        "rem_min":     _vs_usual("rem", 1 / 60),
        "hrv":         _vs_usual("hrv"),
    }

    health_context = {
        "today": {
            "readiness_score":     t_rdy.get("score"),
            "sleep_score":         t_sl.get("score"),
            "hrv":                 t_sm.get("hrv"),
            "rhr":                 t_sm.get("rhr"),
            "deep_min":            round(t_sm["deep"] / 60) if t_sm.get("deep") else None,
            "rem_min":             round(t_sm["rem"] / 60) if t_sm.get("rem") else None,
            "vs_usual":            {k: v for k, v in _vs.items() if v},
            "segments":            t_sm.get("segments"),
            # Activity = YESTERDAY's complete day (see note above where y_act is set).
            "activity_score":      y_act.get("score"),
            "steps":               y_act.get("steps"),
            "sleep_hours":         round(t_sm["total"] / 3600, 1) if t_sm.get("total") else None,
            "body_fat_percentage": ah_today.get("body_fat_percentage"),
            "vo2_max":             ah_today.get("vo2_max"),
        },
        "seven_day": {
            "hrv_avg":       hrv_avg,
            "hrv_direction": hrv_direction,
            "sleep_avg":     round(sum(sleep_vals) / len(sleep_vals) / 3600, 1) if sleep_vals else None,
            "readiness_avg": round(sum(rdy_vals) / len(rdy_vals)) if rdy_vals else None,
            "sleep_facts":   _sleep_week_facts(smm, recent_days),
        },
        "coaching": {"short_term": short_text},
        "is_oura_user": bool(_is_oura_user),
        "change_gate": _briefing_change_gate(user_id, today_str),
        "yesterday_load": _yesterday_load(am, _yest, y_act.get("steps")),
        "wins": _briefing_wins(today_str, rm, slm, am, {**smm, today_str: t_sm} if t_sm else {k: v for k, v in smm.items() if k != today_str}, _yest),
    }

    # Data-freshness advisory — critical for the briefing since Fable's
    # re-eval caught this surface hallucinating "should show up in an
    # hour or two" nine days after the last sync. The prompt now has a
    # hard rule to acknowledge stale data instead of inventing recency.
    try:
        health_context["freshness_advisory"] = freshness.build_freshness_advisory(user_id)
    except Exception:
        health_context["freshness_advisory"] = None

    # Fable Round 2 #3 — same shared AI context bundle chat reads from.
    # The briefing is where a lot of "we surfaced X" claims originate,
    # so it needs to see the flags + insights + goal too.
    try:
        import ai_context as _aic
        _aic.merge_into(health_context, user_id, profile)
    except Exception:
        pass

    # No-data short-circuit: if there's nothing meaningful in today's metrics
    # OR the 7-day context, skip the Claude call and return a friendly static
    # welcome. Avoids an awkward AI "I have no data" note and saves the API
    # call for brand-new / manual-only users.
    _today_metrics = health_context.get("today") or {}
    _seven = health_context.get("seven_day") or {}
    _has_any_data = any(v is not None for v in _today_metrics.values()) or \
                    any(v is not None for v in (_seven.get("hrv_avg"), _seven.get("sleep_avg"), _seven.get("readiness_avg")))
    if not _has_any_data:
        welcome = (
            "Welcome to BackNine! Once you connect a tracker or log your first "
            "workout or weigh-in, I'll open every day with a briefing tailored to "
            "your numbers right here.\n\n"
            "In the meantime — tap below to chat with me about your goals, or head "
            "to the Metrics tab to set up Apple Health."
        )
        return {
            "date":                today_str,
            "narrative":           welcome,
            "prediction_streak":   None,
            "prediction_accuracy": None,
            "generated_at":        None,
            "cached":              False,
            "app_streak":          _compute_app_streak(user_id, today_str),
            "has_data":            False,
            "sleep_status":        "ok",
        }

    # Prediction status — used both for the prompt AND returned to the client
    try:
        history  = prd.get_history(user_id, days=60)
        accuracy = prd.compute_accuracy(history)
        resolved = accuracy.get("resolved") or []
        last_resolved = resolved[0] if resolved else None
        prediction_status = {
            "streak":         accuracy.get("streak"),
            "accuracy_pct":   accuracy.get("accuracy_pct"),
            "last_predicted": last_resolved.get("predicted") if last_resolved else None,
            "last_actual":    last_resolved.get("actual")    if last_resolved else None,
        }
    except Exception:
        prediction_status = {"streak": 0, "accuracy_pct": None, "last_predicted": None, "last_actual": None}

    # Proactive observations — runs once per dashboard load (dedup'd by date).
    # Best-effort: a failure here must never block the briefing.
    try:
        accuracy_block = {"streak": prediction_status.get("streak", 0)}
        obs.generate_and_upsert(
            user_id,
            smm=smm,
            prediction_accuracy=accuracy_block,
            insights=[],
            today=today_str,
        )
    except Exception:
        pass

    profile = _get_profile(user_id)

    # Active goal pace — lets Coach Al nudge toward the user's committed goal
    # ("ahead of pace", "a little behind") right in the morning note. Best-effort;
    # uses the device-local date so week/days-left line up with the goal card.
    try:
        _ag = gl.get_active_goal(user_id, today_str)
        health_context["active_goal"] = _ag if (_ag and _ag.get("pace")) else None
    except Exception:
        health_context["active_goal"] = None

    # Nutrition recap + body composition for the briefing, mirroring chat. We pull
    # YESTERDAY's macros (the just-completed day — today's log is empty in the
    # morning) plus the latest logged weigh-in/trend. Best-effort; also prefer the
    # user's logged body-fat over Apple Health for consistency.
    try:
        _yest = (datetime.strptime(today_str, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
        _nsnap = nutr.coach_snapshot(user_id, _yest)
        health_context["nutrition"] = _nsnap.get("nutrition")
        health_context["body"] = _nsnap.get("body")
        _bf = (_nsnap.get("body") or {}).get("body_fat_pct")
        if _bf is not None and health_context.get("today"):
            health_context["today"]["body_fat_percentage"] = _bf
    except Exception:
        health_context["nutrition"] = None
        health_context["body"] = None

    # Daily milestone events for the Pulse feed — only positive wins broadcast
    # to friends. Dedup'd by (user_id, kind, anchor_date) via payload.date so
    # each milestone fires at most once per day. Bad news (HRV drops, poor
    # sleep) stays private in coach_observations above.
    #
    # Backfill: when we run for a user, we replay the last 7 days of their
    # data through the detector to catch milestones that should have fired
    # but didn't (e.g., the milestone code didn't exist yet, or the user
    # didn't open the dashboard that day). Backfilled events are timestamped
    # on the actual anchor date so the feed reads chronologically.
    try:
        m_anchor, _m_rdy, _m_sl, _m_act, _m_sm = _resolve_oura_anchor(user_id, rm, slm, am, smm)
        frd.generate_milestones_with_backfill(
            user_id,
            (profile or {}).get("name") or "Friend",
            rm=rm, slm=slm, am=am, smm=smm,
            today=m_anchor,
            backfill_days=7,
            prediction_streak=prediction_status.get("streak"),
        )
    except Exception:
        pass

    # ── Friend milestone backfill ───────────────────────────────────────────
    # Pulse goes from empty to alive: every time the current user opens their
    # dashboard, we also run the milestone detector across each of their
    # friends' cached Oura data. The friend doesn't need to log in for their
    # great-sleep / HRV-rebound / personal-best events to surface in our user's
    # feed — they're already in oura_daily_cache (webhooks keep it warm).
    #
    # Cost is bounded: small friend count × 7-day window × cheap dedup query.
    # All best-effort; one slow friend lookup can't block the briefing response.
    try:
        my_friends = frd.list_friends(user_id)
    except Exception:
        my_friends = []
    for friend in my_friends:
        try:
            f_uid  = friend.get("user_id")
            f_name = friend.get("name") or "Friend"
            if not f_uid:
                continue
            f_rm, f_slm, f_am, f_smm = oc.get_days(f_uid, days=10)
            f_anchor, _, _, _, _ = _resolve_oura_anchor(f_uid, f_rm, f_slm, f_am, f_smm)
            frd.generate_milestones_with_backfill(
                f_uid,
                f_name,
                rm=f_rm, slm=f_slm, am=f_am, smm=f_smm,
                today=f_anchor,
                backfill_days=7,
                prediction_streak=None,  # we don't track other users' streaks here
            )
        except Exception:
            continue

    # Pull yesterday's mood check-in (if any) so Coach Al can reference how
    # the user actually felt yesterday vs what their watch said.
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo  # type: ignore
    _y = (datetime.strptime(today_str, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
    yesterday_checkin = _get_checkin(user_id, _y)
    yesterday_mood = (yesterday_checkin or {}).get("mood")

    # Layer 2 (David 2026-07-27): pick today's briefing type based on
    # what today is actually about. Silent fallback to "default" if the
    # picker errors — the briefing still generates in the standard shape.
    briefing_type = "default"
    type_ctx: dict = {}
    try:
        import briefing_types as _bt
        _today_d = datetime.strptime(today_str, "%Y-%m-%d").date()
        briefing_type, type_ctx = _bt.pick_type(user_id, _today_d)
    except Exception:
        pass

    # Generate the narrative — but never pay twice for the same thing
    # (2026-12-02, "burning through Coach credits"):
    #  · a briefing written before today's data landed is not stored in the
    #    database, so every app open used to write a new one. It is now held
    #    in memory for three hours, until today's signal arrives.
    #  · a failed generation (up to three model calls) used to be retried on
    #    every open. Ten-minute cooldown.
    _bm_key = (user_id, today_str)
    _bm = _BRIEFING_MEMO.get(_bm_key)
    _bm_now = _time.time()
    narrative = None
    if _bm and not refresh:
        if _bm.get("failed_at") and _bm_now - _bm["failed_at"] < 600:
            raise HTTPException(status_code=503, detail="briefing unavailable — retrying shortly")
        # Only the not-stored case: once today has signal the row is in
        # daily_briefings, and a changed night must be free to regenerate.
        if (_bm.get("narrative") and not today_has_signal
                and _bm_now - _bm.get("at", 0) < 3 * 3600):
            narrative = _bm["narrative"]
    try:
        if narrative is None:
            narrative = brf.generate(
                health_context,
                profile,
                prediction_status,
                yesterday_mood=yesterday_mood,
                briefing_type=briefing_type,
                type_ctx=type_ctx,
            )
            if len(_BRIEFING_MEMO) > 500:
                _BRIEFING_MEMO.clear()
            if today_has_signal:
                _BRIEFING_MEMO.pop(_bm_key, None)
            else:
                _BRIEFING_MEMO[_bm_key] = {"narrative": narrative, "at": _bm_now}
    except RuntimeError as e:
        _BRIEFING_MEMO[_bm_key] = {"failed_at": _bm_now}
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        _BRIEFING_MEMO[_bm_key] = {"failed_at": _bm_now}
        # Full traceback to Render logs (David 2026-09-11): this except
        # used to swallow the stack trace, leaving nothing but a bare
        # "500" access line — undebuggable from the dashboard.
        log.exception("briefing generation failed for %s", user_id)
        raise HTTPException(status_code=500, detail=f"briefing generation failed: {e}")

    # Save to cache (best-effort — never crash the dashboard over a write).
    # Cache once today has real signal (or for no-wearable users). A briefing
    # forced out with allow_no_sleep while today is still empty is NOT cached, so
    # the next open regenerates the real one once data lands. (Coach Al can be
    # re-run any time via Regenerate to fold in sleep detail that synced later.)
    # `narrative.strip()` guard (David 2026-09-15): an all-thinking
    # Sonnet 5 response once produced an empty narrative that got
    # CACHED, so every load that day served a blank briefing. Never
    # cache emptiness.
    if db and narrative and narrative.strip() and (today_has_signal or not recent_signal):
        try:
            db.table("daily_briefings").upsert(
                {
                    "user_id":             user_id,
                    "date":                today_str,
                    "narrative":           narrative,
                    # What it was written from; a later change regenerates it.
                    # A provisional night stores zeros so the full night always does.
                    "inputs":              {**_briefing_inputs(t_sm, t_sl, t_rdy), "regen": _auto_regen_count,
                                            "provisional": _night_provisional},
                    "prediction_streak":   prediction_status.get("streak"),
                    "prediction_accuracy": prediction_status.get("accuracy_pct"),
                },
                on_conflict="user_id,date",
            ).execute()
        except Exception:
            pass

    # Sync-nudge signal (David 2026-07-09): when the sleep score is
    # present but the detailed session (duration/HRV/RHR) isn't, AND
    # the user is on the front-half of their day (10am+ local), it's
    # very likely the ring hasn't synced yet. Set a flag the frontend
    # renders as a subtle "Open the Oura app to nudge the sync" hint.
    # We do NOT gate the narrative on this — the coach still speaks
    # to what's there. The hint is purely UX.
    ring_sync_hint = False
    try:
        _has_score = bool((t_sl.get("score") or 0) > 0) or bool((t_rdy.get("score") or 0) > 0)
        _has_session = bool(t_sm.get("total"))
        # Only fire past ~10am local (Oura usually publishes within a
        # few hours of wake; earlier than that we just wait quietly).
        from zoneinfo import ZoneInfo as _Z
        _local_hour = datetime.now(tz=_Z("America/New_York")).hour
        if _has_score and not _has_session and _local_hour >= 10:
            ring_sync_hint = True
    except Exception:
        pass

    # Layer 2 UI label — small badge like "Sunday recap" or "Testing
    # check-in" so users see the variety at a glance. Silent fallback
    # to the generic label if the module is unavailable.
    briefing_type_label = "Today's briefing"
    try:
        import briefing_types as _bt
        briefing_type_label = _bt.label_for(briefing_type)
    except Exception:
        pass

    return {
        "date":                today_str,
        "narrative":           narrative,
        "prediction_streak":   prediction_status.get("streak"),
        "prediction_accuracy": prediction_status.get("accuracy_pct"),
        # Stamp the live-generated briefing so the UI can show "from 7:14am" —
        # was None before, which left the user guessing how stale the numbers were.
        "generated_at":        datetime.now(timezone.utc).isoformat(),
        "cached":              False,
        "app_streak":          _compute_app_streak(user_id, today_str),
        "has_data":            True,
        "sleep_status":        "ok",
        "ring_sync_hint":      ring_sync_hint,
        "briefing_type":       briefing_type,
        "briefing_type_label": briefing_type_label,
    }


# ── Friends ───────────────────────────────────────────────────────────────────

def _display_name_for(user_id: str) -> str:
    """Pull the user's display name from their profile, falling back to a default.

    The fallback used to be "BackNine user", which surfaced awkwardly in friend
    lists and the Pulse feed when a user hadn't filled in their profile yet.
    "Friend" reads more naturally; read paths (list_friends, list_friend_events)
    also live-join against user_profiles so a name set later surfaces immediately.
    """
    try:
        prof = _get_profile(user_id)
        return (prof.get("name") or "").strip() or "Friend"
    except Exception:
        return "Friend"


@app.post("/api/friends/invite")
async def create_friend_invite(request: Request):
    """Generate a one-time invite code for the current user to share.

    Optional body: { relationship_type } — the inviter's tag for how
    they know the invitee (partner/parent/adult_child/sibling/friend/
    colleague/other). Metadata-only; drives no user-facing behavior.
    Used post-launch to measure family-graph demand signal."""
    session = _require_session(request)
    user_id = session["user_id"]
    rel_type: Optional[str] = None
    try:
        body = await request.json()
        rel_type = (body.get("relationship_type") or "").strip() or None
    except Exception:
        pass  # body optional; missing = plain invite
    try:
        return frd.create_invite(
            user_id,
            _display_name_for(user_id),
            relationship_type=rel_type,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not create invite: {e}")


def _split_league_code(raw: str) -> tuple[str, Optional[int]]:
    """An invite link's code is `CODE` or `CODE.<league id>` (2026-12-10:
    a player in several leagues invites to a particular one)."""
    code, _, tail = (raw or "").strip().upper().partition(".")
    try:
        gid = int(tail) if tail else None
    except ValueError:
        gid = None
    return code, gid


def _join_league_from_friendship(result, accepter_id: str, gid: Optional[int] = None) -> None:
    """An invite is an invitation to the inviter's league (2026-12-10).
    `result` is the friendship row an accept returned. Best-effort: a
    league hiccup never fails the friend connection."""
    try:
        if not isinstance(result, dict) or result.get("self"):
            return
        a, b = result.get("user_id_a"), result.get("user_id_b")
        inviter = result.get("referrer_id") or result.get("initiated_by")
        if inviter == accepter_id or not inviter:
            inviter = a if b == accepter_id else b if a == accepter_id else None
        if inviter and inviter != accepter_id:
            lg.join_inviters_league(get_supabase(), inviter, accepter_id, gid)
    except Exception:
        log.exception("league join after invite failed for %s", accepter_id[:10])


@app.post("/api/friends/accept")
async def accept_friend_invite(request: Request):
    """Accept a friend code by pasting it. Body: { code }.

    Handles BOTH code types — a one-time invite code or a reusable referral
    (share-card) code — so any code we hand out works here, any time."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    code, _lg_id = _split_league_code(body.get("code") or "")
    if not code:
        raise HTTPException(status_code=400, detail="code is required")
    try:
        result = frd.accept_any_code(code, user_id, _display_name_for(user_id))
        # If the helper surfaced a referrer (the inviter who owns the code),
        # credit them with a free month. Today the credit stays pending
        # until Stripe lands and we apply discounts at billing time.
        referrer_id = (result or {}).get("referrer_id") if isinstance(result, dict) else None
        if referrer_id:
            _credit_referral(referrer_id, user_id, months=1)
        _join_league_from_friendship(result, user_id, _lg_id)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not accept code: {e}")


@app.get("/api/friends/referral")
def get_friend_referral(request: Request):
    """Return the current user's stable, reusable referral code for share cards."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return frd.get_or_create_referral(user_id, _display_name_for(user_id))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not create referral: {e}")


@app.post("/api/friends/referral/accept")
async def accept_friend_referral(request: Request):
    """Auto-connect via a reusable referral code from a shared card. Body: { code }."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    code, _lg_id = _split_league_code(body.get("code") or "")
    if not code:
        raise HTTPException(status_code=400, detail="code is required")
    try:
        result = frd.accept_referral(code, user_id, _display_name_for(user_id))
        if isinstance(result, dict) and result.get("self"):
            return {"ok": True, "self": True}
        _join_league_from_friendship(result, user_id, _lg_id)
        return {"ok": True, **(result if isinstance(result, dict) else {})}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not accept referral: {e}")


# ── Weekly Leagues ────────────────────────────────────────────────────────────

@app.get("/api/leagues/current")
def get_current_league(request: Request, league: Optional[int] = None):
    """Join (or fetch) this week's league for the current user and return live
    standings ranked by weekly step count. Soft-fails to an empty payload so a
    league hiccup never breaks the Scorecard."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo  # type: ignore
    today_et = datetime.now(tz=ZoneInfo("America/New_York")).date().isoformat()
    try:
        return lg.get_current_league(user_id, today_et, tier=league)
    except Exception:
        log.exception("league card failed for %s", user_id[:10])
        return {"league": None, "standings": [], "me_rank": None, "days_left": None, "member_count": 0}


LEAGUE_INVITE_BASE = os.getenv("PUBLIC_APP_URL", "https://www.backnine.health").rstrip("/")


@app.get("/api/leagues/invite")
def get_league_invite(request: Request, league: Optional[int] = None):
    """Everything the organizer needs to bring people in (2026-12-10): the
    league's name, a reusable link that joins THIS league, and a ready-made
    message to send with it."""
    session = _require_session(request)
    user_id = session["user_id"]
    db = get_supabase()
    gid = league if (league is not None and lg.is_member(db, user_id, league)) else lg.ensure_league(db, user_id)
    info = lg.group_info(db, gid)
    ref = frd.get_or_create_referral(user_id, _display_name_for(user_id))
    url = f"{LEAGUE_INVITE_BASE}/?ref={ref['code']}.{gid}"
    members = lg.group_member_ids(db, gid)
    message = (
        "I'm running a weekly health league on BackNine and want you in it. "
        "It reads the Apple Watch or Oura ring you already wear and scores each of us "
        "against our own usual, so it's fair whatever shape you're in. "
        "Last place buys the coffee. Takes two minutes to join: " + url
    )
    return {
        "league": {"id": gid, "name": info.get("name") or "Your League",
                   "is_owner": info.get("owner_user_id") == user_id, "member_count": len(members)},
        "code": ref["code"], "url": url, "message": message,
        "start_url": f"{LEAGUE_INVITE_BASE}/start",
        "leagues": lg.league_cards(db, user_id),
    }


@app.post("/api/leagues/name")
async def rename_league(request: Request):
    """The organizer names the league. Body: { name, league }."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    name = " ".join(str(body.get("name") or "").split())[:40]
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="name is too short")
    db = get_supabase()
    try:
        gid = int(body.get("league")) if body.get("league") is not None else lg.default_league(db, user_id)
    except (TypeError, ValueError):
        gid = None
    info = lg.group_info(db, gid) if gid is not None else {}
    if gid is None or info.get("owner_user_id") != user_id:
        raise HTTPException(status_code=403, detail="only the organizer can rename the league")
    db.table("league_groups").update({"name": name}).eq("id", gid).execute()
    return {"ok": True, "name": name}


@app.post("/api/leagues/create")
async def create_league(request: Request):
    """Start another league (2026-12-10): the caller is its organizer and
    first player, and keeps every league they already play in. Body: { name }."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    db = get_supabase()
    if len(lg.leagues_of(db, user_id)) >= lg.MAX_LEAGUES_PER_PLAYER:
        raise HTTPException(status_code=400, detail=f"you can play in up to {lg.MAX_LEAGUES_PER_PLAYER} leagues")
    try:
        gid = lg.create_group(db, user_id, name=body.get("name"))
    except Exception as e:
        log.exception("league create failed for %s", user_id[:10])
        raise HTTPException(status_code=500, detail=f"could not create the league: {e}")
    return {"ok": True, "league": {"id": gid, **{k: v for k, v in lg.group_info(db, gid).items() if k == "name"}}}


@app.post("/api/leagues/leave")
async def leave_league(request: Request):
    """Leave one league. Body: { league }. Your other leagues are untouched."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    db = get_supabase()
    try:
        gid = int(body.get("league"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="league is required")
    if not lg.is_member(db, user_id, gid):
        raise HTTPException(status_code=404, detail="you are not in that league")
    lg.leave_group(db, user_id, gid)
    return {"ok": True}


@app.get("/api/leagues/pace")
def get_week_pace(request: Request, date: Optional[str] = None):
    """Where this week lands if you keep going like this (David 2026-10-30,
    after Oura's weekly Cardio Effort card). Daily snapshots so far, par,
    a same-pace projection, and what it takes over the days left — all
    precomputed in week_pace.py. Soft-fails to an empty payload."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        today_iso = date if date and len(date) == 10 else None
        if not today_iso:
            from zoneinfo import ZoneInfo
            today_iso = datetime.now(tz=ZoneInfo("America/New_York")).date().isoformat()
        import week_pace as wp
        return wp.compute(user_id, today_iso)
    except Exception as e:
        log.warning("week_pace failed for %s: %s", user_id, e)
        return {"days": [], "net": None, "projected": None, "sentence": None, "bands": []}


# ── Groups (Crews) ────────────────────────────────────────────────────────────

@app.get("/api/groups")
def list_user_groups(request: Request):
    session = _require_session(request)
    try:
        return {"groups": grp.list_groups(session["user_id"])}
    except Exception:
        return {"groups": []}


@app.post("/api/groups")
async def create_user_group(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    try:
        return grp.create_group(user_id, name, _display_name_for(user_id))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not create group: {e}")


@app.post("/api/groups/join")
async def join_user_group(request: Request):
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    code = (body.get("code") or "").strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="code is required")
    try:
        return grp.join_group(code, user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not join group: {e}")


@app.post("/api/groups/{group_id}/leave")
def leave_user_group(group_id: str, request: Request):
    session = _require_session(request)
    grp.leave_group(session["user_id"], group_id)
    return {"status": "left"}


@app.get("/api/groups/{group_id}/messages")
def get_group_messages(group_id: str, request: Request):
    session = _require_session(request)
    try:
        return {"messages": grp.list_messages(session["user_id"], group_id)}
    except PermissionError:
        raise HTTPException(status_code=403, detail="Not a member of this group")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/groups/{group_id}/messages")
async def post_group_message(group_id: str, request: Request):
    session = _require_session(request)
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    try:
        return grp.post_message(session["user_id"], group_id, text)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Not a member of this group")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/groups/{group_id}/standings")
def get_group_standings(group_id: str, request: Request):
    session = _require_session(request)
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo  # type: ignore
    today_et = datetime.now(tz=ZoneInfo("America/New_York")).date().isoformat()
    try:
        return grp.get_standings(session["user_id"], group_id, today_et)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Not a member of this group")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/groups/{group_id}/goal")
async def set_group_goal(group_id: str, request: Request):
    session = _require_session(request)
    body = await request.json()
    try:
        return grp.set_goal(session["user_id"], group_id, body.get("goal"))
    except PermissionError:
        raise HTTPException(status_code=403, detail="Not a member of this group")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/groups/{group_id}/weekly-recap")
def get_group_weekly_recap(group_id: str, request: Request, week: Optional[str] = None):
    """Aggregated weekly recap across all members of the group.
    Returns totals, leaderboard, top performers, and a one-line group
    voice headline. Membership-checked."""
    session = _require_session(request)
    # We rely on Supabase membership in groups.py; the recap aggregator
    # also returns empty for unknown groups so no info leaks.
    try:
        # Membership check via groups.get_standings — raises PermissionError
        # if the caller isn't a member.
        grp.get_standings(session["user_id"], group_id, _et_today())
    except PermissionError:
        raise HTTPException(status_code=403, detail="Not a member of this group")
    except Exception:
        # If standings blows up for unrelated reasons, fall through; the
        # recap aggregator handles missing data gracefully.
        pass
    return wrecap.build_group_payload(group_id, week)


@app.get("/api/groups/{group_id}/challenges")
def list_group_challenges_route(group_id: str, request: Request):
    """All challenges scoped to this group (visibility='group'). Membership-checked."""
    session = _require_session(request)
    try:
        grp.get_standings(session["user_id"], group_id, _et_today())
    except PermissionError:
        raise HTTPException(status_code=403, detail="Not a member of this group")
    except Exception:
        pass
    return {"challenges": chl.list_group_challenges(group_id, session["user_id"])}


@app.post("/api/groups/{group_id}/challenges")
async def create_group_challenge_route(group_id: str, request: Request):
    """Spin up a group-scoped challenge. Only group members can create.
    Body: { name, type, target, duration_days, custom_unit? }."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        grp.get_standings(user_id, group_id, _et_today())
    except PermissionError:
        raise HTTPException(status_code=403, detail="Not a member of this group")
    except Exception:
        pass
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Challenge name is required")
    profile = _get_profile(user_id) or {}
    display_name = (profile.get("name") or "").strip() or "Friend"
    try:
        return chl.create_challenge(
            name           = name,
            challenge_type = body.get("type") or "custom",
            target         = float(body.get("target") or 0),
            duration_days  = int(body.get("duration_days") or 7),
            creator_name   = display_name,
            user_id        = user_id,
            custom_unit    = body.get("custom_unit"),
            group_id       = group_id,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/community/friends-glance")
def get_friends_glance(request: Request):
    """Friend pulse strip — each friend's this-week activity rolled up.
    Powers the horizontal scroll card at the top of the PulseFeed."""
    session = _require_session(request)
    return fr_glance.build_payload(session["user_id"])


# ── Oura tags (sauna, alcohol, caffeine, etc.) ───────────────────────────────

@app.get("/api/oura/tags")
def list_oura_tags(request: Request, days: int = 30, today: Optional[str] = None):
    """User's Oura enhanced_tag entries from the last N days, decorated
    with friendly display info. Also returns just today's tags as a
    convenience for the Scorecard pill row."""
    session = _require_session(request)
    uid     = session["user_id"]
    today_iso = today if (today and _valid_ymd(today)) else _user_local_today_iso(request)
    return {
        "tags":   otags.list_tags(uid, days=days),
        "today":  otags.today_tags(uid, today_iso),
    }


@app.get("/api/insights/tag-correlations")
def get_tag_correlations(request: Request, days: int = 60):
    """For each Oura tag the user has logged at least 3 times, return
    observational deltas between tag-positive and tag-negative days
    across sleep duration, sleep efficiency, HRV, RHR, readiness. Powers
    the Lifestyle Correlations card on the Insights page."""
    session = _require_session(request)
    return otags.correlate_tags(session["user_id"], days=days)


# ── Private reflection journal ────────────────────────────────────────────
# Hard privacy bar: journal text is per-user, NEVER surfaced in PulseFeed,
# friend events, Weekly Recap, or Group chat. Coach Al sees recent entries
# inside the user's own private chat with an explicit system-prompt
# instruction that the content stays in that conversation only.

@app.get("/api/journal/today")
def get_journal_today(request: Request):
    """Return today's journal entry for the user, plus the current
    multi-day streak and the suggested-tag set used by the composer."""
    session = _require_session(request)
    uid = session["user_id"]
    today = _user_local_today_iso(request)
    return {
        "entry":          jrnl.get_entry(uid, today),
        "streak_days":    jrnl.get_streak(uid, today),
        "suggested_tags": jrnl.SUGGESTED_TAGS,
        "date":           today,
    }


@app.post("/api/journal")
async def save_journal(request: Request):
    """Upsert today's (or a specified date's) journal entry.
    Body: { text: string, tags?: string[], date?: 'YYYY-MM-DD' }
    Empty text deletes any existing entry for that date."""
    session = _require_session(request)
    uid = session["user_id"]
    body = await request.json()
    date_in = (body.get("date") or "").strip()
    if not date_in or not _valid_ymd(date_in):
        date_in = _user_local_today_iso(request)
    text = (body.get("text") or "")
    tags = body.get("tags") or []
    saved = jrnl.save_entry(uid, date_in, text, tags if isinstance(tags, list) else [])
    streak = jrnl.get_streak(uid, date_in)
    return {"entry": saved, "streak_days": streak, "date": date_in}


@app.get("/api/journal/recent")
def get_journal_recent(request: Request, days: int = 14):
    """User's recent entries, newest first. Used to power the Insights
    page list view (not currently surfaced — kept for future expansion)."""
    session = _require_session(request)
    return {"entries": jrnl.list_recent(session["user_id"], days=days)}


# ── Coach Al persistent memory ──────────────────────────────────────────
# Fable IMPROVE #2: user-authored facts (injuries, preferences, goals,
# medical context) that Coach Al carries across every chat session.
# Privacy: memories are per-user, backend-only access, never shared.

@app.get("/api/coach/memory")
def list_coach_memory(request: Request):
    """User's saved memories + the category catalog for the composer."""
    session = _require_session(request)
    return {
        "memories":   cmem.list_memories(session["user_id"]),
        "categories": [
            {"key": c, **cmem.CATEGORY_DISPLAY[c]} for c in cmem.CATEGORIES
        ],
        "max_content_len": cmem.MAX_CONTENT_LEN,
    }


@app.post("/api/coach/memory")
async def add_coach_memory(request: Request):
    """Body: { category, content }. Both required."""
    session = _require_session(request)
    body = await request.json()
    saved = cmem.add_memory(
        session["user_id"],
        (body.get("category") or "other"),
        (body.get("content") or ""),
    )
    if not saved:
        raise HTTPException(status_code=400, detail="content required and must be non-empty")
    return saved


@app.patch("/api/coach/memory/{memory_id}")
async def update_coach_memory(memory_id: str, request: Request):
    """Body: { category?, content? }. At least one required."""
    session = _require_session(request)
    body = await request.json()
    updated = cmem.update_memory(
        session["user_id"], memory_id,
        category=body.get("category"),
        content=body.get("content"),
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Memory not found or nothing to update")
    return updated


@app.delete("/api/coach/memory/{memory_id}")
def delete_coach_memory(memory_id: str, request: Request):
    """Soft-delete via active=false."""
    session = _require_session(request)
    ok = cmem.delete_memory(session["user_id"], memory_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"status": "deleted"}


@app.get("/api/journal/correlations")
def get_journal_correlations(request: Request, days: int = 60):
    """For each journal tag used ≥3 times in the window, observational
    deltas vs. sleep / HRV / RHR / readiness. Powers a future card on
    the Insights page (extends the Oura tag correlations to include
    journal-driven tags too)."""
    session = _require_session(request)
    return jrnl.correlate_tags(session["user_id"], days=days)


# ── Goals (Coach Al program) ──────────────────────────────────────────────────

def _et_today() -> str:
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo  # type: ignore
    return datetime.now(tz=ZoneInfo("America/New_York")).date().isoformat()


@app.get("/api/goals/active")
def get_active_goal(request: Request):
    session = _require_session(request)
    try:
        return {"goal": gl.get_active_goal(session["user_id"], _et_today())}
    except Exception:
        return {"goal": None}


@app.get("/api/goals/metrics")
def get_goal_metrics(request: Request):
    session = _require_session(request)
    try:
        return {"metrics": gl.metrics_snapshot(session["user_id"])}
    except Exception:
        return {"metrics": []}


@app.post("/api/goals")
async def create_goal(request: Request):
    session = _require_session(request)
    body = await request.json()
    metric = (body.get("metric") or "").strip()
    target = body.get("target")
    duration_weeks = body.get("duration_weeks") or 6
    if not metric or target is None:
        raise HTTPException(status_code=400, detail="metric and target are required")
    try:
        return gl.create_goal(session["user_id"], metric, float(target), int(duration_weeks), _et_today())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not create goal: {e}")


@app.post("/api/goals/{goal_id}/complete")
def complete_goal(goal_id: str, request: Request):
    session = _require_session(request)
    gl.set_status(session["user_id"], goal_id, "completed")
    return {"status": "completed"}


@app.delete("/api/goals/{goal_id}")
def abandon_goal(goal_id: str, request: Request):
    session = _require_session(request)
    gl.set_status(session["user_id"], goal_id, "abandoned")
    return {"status": "abandoned"}


@app.post("/api/goals/{goal_id}/regenerate")
def regenerate_goal_plan(goal_id: str, request: Request):
    """Regenerate the cached Coach Al plan on an existing goal — picks up
    any prompt updates (voice block changes, new rules) without making the
    user re-create the goal from scratch."""
    session = _require_session(request)
    today_iso = _user_local_today_iso(request)
    row = gl.regenerate_plan(session["user_id"], goal_id, today_iso)
    if row is None:
        raise HTTPException(status_code=404, detail="Goal not found or could not be regenerated")
    return row


# ── Achievements / badges ─────────────────────────────────────────────────────

@app.get("/api/friends")
def list_friends(request: Request):
    """List the current user's accepted friendships."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return {"friends": frd.list_friends(user_id)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/friends/{friend_user_id}")
def remove_friend(friend_user_id: str, request: Request):
    """Soft-remove an existing friendship (sets deleted_at; recoverable)."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return frd.remove_friend(user_id, friend_user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/friends/restore/{friend_user_id}")
def restore_friend(friend_user_id: str, request: Request):
    """Restore a soft-deleted friendship by clearing deleted_at.

    Useful when the auto-restore-on-re-accept path isn't available (e.g.,
    your friend can't re-invite right now). Idempotent — restoring an
    already-active friendship is a no-op.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return frd.restore_friend(user_id, friend_user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/friends/events/{event_id}")
def get_single_friend_event(event_id: str, request: Request):
    """Single hydrated event — used by the notification deep-link path so the
    targeted event can be shown even when it's older than the recent feed
    window. 404 if the viewer isn't permitted to see it."""
    session = _require_session(request)
    user_id = session["user_id"]
    event = frd.get_friend_event(user_id, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


@app.get("/api/friends/events")
def list_friend_events(request: Request, limit: int = 30):
    """Recent activity events from the user's friends + themselves."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return {"events": frd.list_friend_events(user_id, limit=min(max(limit, 1), 100))}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Coach Al observations ─────────────────────────────────────────────────────

@app.get("/api/observations")
def list_observations(request: Request, limit: int = 20, include_dismissed: bool = False):
    """Return the user's recent Coach Al observations (unread first)."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        items = obs.list_observations(user_id, limit=min(max(limit, 1), 100), include_dismissed=include_dismissed)
        unread = obs.unread_count(user_id)
        return {"observations": items, "unread_count": unread}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/observations/{observation_id}/read")
def mark_observation_read(observation_id: str, request: Request):
    """Mark a single observation as read."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return obs.mark_read(user_id, observation_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/observations/{observation_id}/dismiss")
def dismiss_observation(observation_id: str, request: Request):
    """Dismiss an observation so it won't be shown again."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return obs.dismiss(user_id, observation_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/friends/events/{event_id}/react")
async def react_to_event(event_id: str, request: Request):
    """Toggle a reaction on a friend's activity event. Body: { emoji }."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    emoji = (body.get("emoji") or "").strip()
    if not emoji:
        raise HTTPException(status_code=400, detail="emoji is required")
    try:
        return frd.toggle_reaction(user_id, event_id, emoji)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _build_user_health_snapshot(user_id: str) -> dict:
    """Compact health snapshot for a single user — used by friend_profile to
    return both the friend's data AND the viewer's data side-by-side.

    Returns: { series: {steps, sleep, hrv, rhr}, longevity, recent_workouts,
               latest_weight }. All fields nullable so a non-Oura / brand-new
               user still gets a valid shape (None/empty values).

    Window: 14 days. The friend-detail modal renders both users' series on
    one chart so 14 days reads "current trend" without crowding 7 days'
    worth of empty space.
    """
    # 14-day sparklines from Oura + AH (steps prefer AH when live). The wider
    # fetch buffer (days=20) gives a few days of slack for backfill / late
    # syncs that may land outside the strict window.
    try:
        rm, slm, am, smm = oc.get_days(user_id, days=20)
    except Exception:
        rm, slm, am, smm = {}, {}, {}, {}

    today_d = datetime.now().date()
    series_steps:  list[dict] = []
    series_sleep:  list[dict] = []
    series_hrv:    list[dict] = []
    series_rhr:    list[dict] = []
    for i in range(14):
        d = (today_d - timedelta(days=13 - i)).isoformat()
        steps_val = None
        try:
            ah_d = ah.get_day(user_id, d)
            if ah_d and ah_d.get("steps") is not None:
                steps_val = ah_d.get("steps")
        except Exception:
            pass
        if steps_val is None:
            steps_val = (am.get(d) or {}).get("steps")
        series_steps.append({"date": d, "value": steps_val})
        series_sleep.append({"date": d, "value": (slm.get(d) or {}).get("score")})
        series_hrv.append  ({"date": d, "value": (smm.get(d) or {}).get("hrv")})
        series_rhr.append  ({"date": d, "value": (smm.get(d) or {}).get("rhr")})

    longevity = {"score": None, "grade": None, "date": None}
    try:
        lon_history = lonh.get_history(user_id, days=14)
        if lon_history:
            latest = lon_history[-1]
            longevity = {
                "score": latest.get("score"),
                "grade": latest.get("grade"),
                "date":  latest.get("date"),
            }
    except Exception:
        pass

    try:
        recent_workouts = (trn.get_workouts(user_id, days=21) or [])[:5]
    except Exception:
        recent_workouts = []

    latest_weight = None
    try:
        wlog = nutr.get_weight_entries(user_id) or []
        if wlog:
            w = wlog[-1]
            latest_weight = {
                "date":            w.get("date"),
                "weight_lbs":      w.get("weight_lbs"),
                "body_fat_pct":    w.get("body_fat_pct"),
                "muscle_mass_lbs": w.get("muscle_mass_lbs"),
            }
    except Exception:
        pass

    # Supplements — shared between confirmed friends so they can compare stacks.
    # Reads the same column the user manages in their own Nutrition tab.
    supplements: list[dict] = []
    try:
        prof = _get_profile(user_id)
        raw = prof.get("supplements") or []
        if isinstance(raw, list):
            # Trust _sanitize_supplements at write-time; here we just defensively
            # copy the shape we expect (name + optional dose/timing).
            for s in raw:
                if isinstance(s, dict) and (s.get("name") or "").strip():
                    supplements.append({
                        "name":   (s.get("name") or "").strip(),
                        "dose":   (s.get("dose") or "").strip() or None,
                        "timing": (s.get("timing") or "").strip() or None,
                    })
    except Exception:
        supplements = []

    # Active goal — surfaced in FriendDetailModal so friends can see what
    # each other is working toward and send cheers. Strips fields a viewer
    # doesn't need to see (plan internals, raw metric type if too detailed)
    # — keeps the public face small: title / target / current / pace / %.
    active_goal: Optional[dict] = None
    try:
        from datetime import date as _today_d
        today_iso = _today_d.today().isoformat()
        full_goal = gl.get_active_goal(user_id, today_iso)
        if full_goal:
            active_goal = {
                "id":           full_goal.get("id"),
                "title":        full_goal.get("title"),
                "metric":       full_goal.get("metric"),
                "baseline":     full_goal.get("baseline"),
                "target":       full_goal.get("target"),
                "current":      full_goal.get("current"),
                "progress_pct": full_goal.get("progress_pct"),
                "deadline":     full_goal.get("deadline"),
                "started_on":   full_goal.get("started_on"),
                "pace":         full_goal.get("pace"),
            }
    except Exception:
        active_goal = None

    return {
        "series": {
            "steps": series_steps,
            "sleep": series_sleep,
            "hrv":   series_hrv,
            "rhr":   series_rhr,
        },
        "longevity":       longevity,
        "recent_workouts": recent_workouts,
        "latest_weight":   latest_weight,
        "supplements":     supplements,
        "active_goal":     active_goal,
    }


@app.get("/api/friends/{friend_user_id}/profile")
def friend_profile(friend_user_id: str, request: Request):
    """A confirmed friend's detail view with side-by-side comparison against
    the viewer's own data. 7-day sparklines (steps/sleep/HRV/RHR), latest
    longevity score, recent workouts, latest weigh-in — for BOTH the friend
    AND the viewer. Auth-gated to confirmed friendships only — 403 otherwise.
    """
    session = _require_session(request)
    me = session["user_id"]
    if not frd.are_friends(me, friend_user_id):
        raise HTTPException(status_code=403, detail="Not friends")

    name = _display_name_for(friend_user_id)
    # Note: badges/XP/levels were removed in the gamification simplification —
    # the league + streaks + leaderboards already drive behavior and the
    # level chip was decorative. `level` and `my_level` no longer set; the
    # response still includes the keys for backward-compat with any client
    # that reads them, but they're always None.

    friend_snap = _build_user_health_snapshot(friend_user_id)
    you_snap    = _build_user_health_snapshot(me)

    return {
        "user_id":         friend_user_id,
        "name":            name,
        "level":           None,  # gamification layer removed; key kept for backwards-compat
        "series":          friend_snap["series"],
        "longevity":       friend_snap["longevity"],
        "recent_workouts": friend_snap["recent_workouts"],
        "latest_weight":   friend_snap["latest_weight"],
        "supplements":     friend_snap["supplements"],
        "active_goal":     friend_snap.get("active_goal"),
        "you": {
            "name":            _display_name_for(me),
            "level":           None,
            "series":          you_snap["series"],
            "longevity":       you_snap["longevity"],
            "recent_workouts": you_snap["recent_workouts"],
            "latest_weight":   you_snap["latest_weight"],
            "supplements":     you_snap["supplements"],
            "active_goal":     you_snap.get("active_goal"),
        },
    }


@app.get("/api/friends/leaderboard")
def friend_leaderboard(request: Request, metric: Optional[str] = None, date: Optional[str] = None):
    """Daily multi-metric leaderboard: self + each friend with all three
    metric values (steps, sleep score, activity score) plus per-metric leader
    flags. The `metric` query param is accepted for backwards compatibility
    but the response now contains every metric so the UI can render all three
    in one card without re-querying.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    # `metric` is kept for backward compat / future per-metric sort needs,
    # but the response always includes all three metric values per entry.
    _ = (metric or "").lower()

    # ── BackNine-estimated ring scores from Apple Health (David
    # 2026-09-11: "so everyone can play"). AH-only friends showed —
    # for Sleep and Activity because those scores were Oura-only.
    # Same estimate_ring_scores engine as the Scorecard rings; used
    # strictly as a FALLBACK after the Oura walk-back finds nothing,
    # so Oura users' native scores always win. Memoized per user —
    # one apple_health_daily fetch each, reused across metrics and
    # the head-to-head tally.
    _ah_est_cache: dict[str, dict] = {}
    _lb_errors: list[str] = []   # swallowed loader errors, surfaced with ?debug_timing=1 (2026-11-03)
    # Request-scoped memo (David 2026-10-27: "Today's Leaderboard took a
    # really long time to load"): the board was reloading each friend's
    # Oura cache 3-4 times and hitting Apple Health day-by-day. One read
    # per friend, reused everywhere below.
    _days_memo: dict[str, tuple] = {}
    _ah_rows_memo: dict[str, dict] = {}

    def _days(uid: str) -> tuple:
        if uid not in _days_memo:
            try:
                _days_memo[uid] = oc.get_days(uid, days=10)
            except Exception as exc:
                _lb_errors.append(f"_days {uid[:8]}: {type(exc).__name__}: {str(exc)[:160]}")
                log.warning("leaderboard _days failed for %s: %r", uid[:8], exc)
                _days_memo[uid] = ({}, {}, {}, {})
        return _days_memo[uid]

    def _ah_day(uid: str, d: str) -> Optional[dict]:
        if uid not in _ah_rows_memo:
            try:
                _ah_rows_memo[uid] = {str(r.get("date")): r for r in ah.get_data(uid, days=10)}
            except Exception as exc:
                _lb_errors.append(f"_ah_day {uid[:8]}: {type(exc).__name__}: {str(exc)[:160]}")
                log.warning("leaderboard _ah_day failed for %s: %r", uid[:8], exc)
                _ah_rows_memo[uid] = {}
        return _ah_rows_memo[uid].get(d)

    def _ah_est(uid: str) -> dict[str, dict]:
        """{date: {"sleep": float|None, "activity": float|None}} estimated."""
        if uid in _ah_est_cache:
            return _ah_est_cache[uid]
        out: dict[str, dict] = {}
        try:
            rows = sorted((ah.get_data(uid, days=14) or []),
                          key=lambda r: str(r.get("date") or ""), reverse=True)
            for i, r in enumerate(rows):
                est = ah.estimate_ring_scores(rows[i:])
                sl = (est.get("sleep") or {}).get("score")
                ac = (est.get("activity") or {}).get("score")
                if sl or ac:
                    out[str(r.get("date"))] = {
                        "sleep":    float(sl) if sl else None,
                        "activity": float(ac) if ac else None,
                    }
        except Exception as exc:
            _lb_errors.append(f"_ah_est {uid[:8]}: {type(exc).__name__}: {str(exc)[:160]}")
            log.warning("leaderboard _ah_est failed for %s: %r", uid[:8], exc)
        _ah_est_cache[uid] = out
        return out

    def _value_for(uid: str, metric: str) -> tuple[Optional[float], str, bool]:
        """Resolve the metric value for a user. Returns
        (value, anchor_date, estimated).

        Robust to today's data not being in the cache yet. For each metric we
        try today's anchor first, then walk backwards through the last 7 days
        looking for a real value. This is what keeps the leaderboard from
        going dark first thing in the morning before Oura/AH have synced.

        Steps prefer Apple Health (live throughout the day). Sleep and
        activity scores come from Oura when available; for AH-only users
        they fall back to BackNine-estimated ring scores (estimated=True).
        """
        try:
            rm, slm, am, smm = _days(uid)
        except Exception:
            rm, slm, am, smm = {}, {}, {}, {}
        anchor, t_rdy, t_sl, t_act, t_sm = _resolve_oura_anchor(uid, rm, slm, am, smm)

        def _walk_back(days_to_check: int = 7):
            """Yield (date_str) from anchor walking backwards. AH-only
            users may have no Oura anchor at all — walk from today so
            the Apple Health fallbacks still get a window to search."""
            try:
                cursor = datetime.strptime(anchor, "%Y-%m-%d").date()
            except Exception:
                cursor = datetime.now().date()
            for i in range(days_to_check):
                yield (cursor - timedelta(days=i)).isoformat()

        if metric == "steps":
            # Clubhouse board (David 2026-10-27): steps and activity show the
            # LAST COMPLETE DAY for everyone. Showing "today so far" for one
            # player next to a full day for another made a correct medal
            # look wrong (5,503 🏅 beside 6,764). Today-so-far lives on the
            # user's own Scorecard, not on a board that compares people.
            days = [d for d in _walk_back() if d != today_str] or list(_walk_back())
            for idx, d in enumerate(days):
                ah_steps = None
                try:
                    ah_day = _ah_day(uid, d)
                    if ah_day is not None and "steps" in ah_day:
                        ah_steps = ah_day.get("steps")
                except Exception:
                    pass
                am_day = am.get(d) or {}
                oura_steps = am_day.get("steps")
                if idx == 0:
                    # Today: take whatever is recorded, even 0.
                    if ah_steps is not None:
                        return float(ah_steps), d, False
                    if oura_steps is not None:
                        return float(oura_steps), d, False
                    continue  # genuinely no record for today → fall back to walking
                # Prior days: only count if non-zero (existing behavior).
                if ah_steps:
                    return float(ah_steps), d, False
                if oura_steps:
                    return float(oura_steps), d, False
            return None, anchor, False

        if metric == "sleep":
            for d in _walk_back():
                sl_day = slm.get(d) or {}
                score = sl_day.get("score")
                # score=0 means ring not worn — skip
                if score and score > 0:
                    return float(score), d, False
            # No Oura sleep score in the window → BackNine-estimated
            # score from Apple Health, if the user has AH data.
            for d in _walk_back():
                est = (_ah_est(uid).get(d) or {}).get("sleep")
                if est:
                    return float(est), d, True
            return None, anchor, False

        if metric == "activity":
            _complete = [d for d in _walk_back() if d != today_str] or list(_walk_back())
            for d in _complete:
                a_day = am.get(d) or {}
                score = a_day.get("score")
                if score and score > 0:
                    return float(score), d, False
            for d in _complete:
                est = (_ah_est(uid).get(d) or {}).get("activity")
                if est:
                    return float(est), d, True
            return None, anchor, False

        return None, anchor, False

    # Pull today's taunt set up-front so the UI knows which preset (if any)
    # the user already sent to each friend today. Use the client's device-local
    # date when provided so the leaderboard's "today" matches the user's clock
    # rather than ET — otherwise the freshness label mislabels current data as
    # "from yesterday" or future for users in PT after 9pm.
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo  # type: ignore
    today_str = (
        date if (date and _valid_ymd(date))
        else datetime.now(tz=ZoneInfo("America/New_York")).date().isoformat()
    )
    taunts_today = frd.taunts_sent_today(user_id, today_str)  # {target_user_id: kind}

    def _per_day_values(uid: str, days: int = 7) -> dict[str, dict]:
        """Return {date_str: {steps, sleep, activity}} for the last N days.
        Used for the head-to-head tally — single fetch per user, then iterate.
        Anchored on the same today_str the rest of the endpoint uses so the
        tally matches the user's actual local day, not server ET.
        """
        try:
            rm, slm, am, smm = _days(uid)
        except Exception:
            return {}
        try:
            today = datetime.strptime(today_str, "%Y-%m-%d").date()
        except Exception:
            today = datetime.now().date()
        out: dict[str, dict] = {}
        for i in range(days):
            d = (today - timedelta(days=i)).isoformat()
            # AH-first for steps
            steps = None
            try:
                ah_day = _ah_day(uid, d)
                if ah_day and ah_day.get("steps"):
                    steps = float(ah_day["steps"])
            except Exception:
                pass
            if steps is None:
                am_day = am.get(d) or {}
                if am_day.get("steps"):
                    steps = float(am_day["steps"])
            sleep_score = (slm.get(d) or {}).get("score")
            act_score   = (am.get(d)  or {}).get("score")
            sleep_v = float(sleep_score) if sleep_score and sleep_score > 0 else None
            act_v   = float(act_score)   if act_score and act_score > 0   else None
            # AH-estimated fallback per day (David 2026-09-11) so the
            # head-to-head tally also works for AH-only friends.
            if sleep_v is None or act_v is None:
                est_d = _ah_est(uid).get(d) or {}
                if sleep_v is None and est_d.get("sleep"):
                    sleep_v = est_d["sleep"]
                if act_v is None and est_d.get("activity"):
                    act_v = est_d["activity"]
            out[d] = {
                "steps":    steps,
                "sleep":    sleep_v,
                "activity": act_v,
            }
        return out

    def _head_to_head(me_days: dict[str, dict], friend_days: dict[str, dict]) -> dict:
        """Tally weekly W/L/T for each metric — me vs friend.
        Only counts days where BOTH have data. A 'tie' is identical values.
        """
        result = {"steps": {"w": 0, "l": 0, "t": 0},
                  "sleep": {"w": 0, "l": 0, "t": 0},
                  "activity": {"w": 0, "l": 0, "t": 0}}
        for d, my in me_days.items():
            theirs = friend_days.get(d)
            if not theirs:
                continue
            for m in ("steps", "sleep", "activity"):
                mv = my.get(m)
                tv = theirs.get(m)
                if mv is None or tv is None:
                    continue
                if mv > tv:   result[m]["w"] += 1
                elif mv < tv: result[m]["l"] += 1
                else:         result[m]["t"] += 1
        return result

    # Cache the current user's 7-day data once — each friend pairing uses it.
    me_days_cache = _per_day_values(user_id)

    per_day_by_uid: dict[str, dict[str, dict]] = {user_id: me_days_cache}

    def _entry_for(uid: str, name: str, is_me: bool) -> dict:
        steps_v, steps_a, steps_e = _value_for(uid, "steps")
        sleep_v, sleep_a, sleep_e = _value_for(uid, "sleep")
        act_v,   act_a,   act_e   = _value_for(uid, "activity")
        h2h = None
        if not is_me:
            try:
                friend_days = _per_day_values(uid)
                per_day_by_uid[uid] = friend_days
                h2h = _head_to_head(me_days_cache, friend_days)
            except Exception:
                h2h = None
        return {
            "user_id":  uid,
            "name":     name,
            "is_me":    is_me,
            # Per-metric value + anchor. `estimated` marks BackNine-computed
            # scores from Apple Health (vs native Oura scores) so the UI
            # can label them ≈ — same transparency contract as the
            # Scorecard rings. David 2026-09-11.
            "steps":    {"value": steps_v, "anchor": steps_a, "estimated": steps_e},
            "sleep":    {"value": sleep_v, "anchor": sleep_a, "estimated": sleep_e},
            "activity": {"value": act_v,   "anchor": act_a,   "estimated": act_e},
            # Weekly engagement points — the inclusive metric everyone earns
            # (check-in, workouts, meals, weigh-ins + step bonus). Non-wearable
            # users still rank here instead of showing all-zero.
            "points":   int(points_map.get(uid, 0)),
            # Weekly Health Span Score — the PRIMARY ranking metric
            # (David 2026-08-18, task #187), matching the Weekly League
            # so the two social surfaces never disagree. None = no
            # snapshot this week (user hasn't opened the app).
            "healthspan": healthspan_map.get(uid),
            # Show-your-math (2026-10-16): the bands behind the score.
            "bands":      (hs_rows_map.get(uid) or {}).get("components") or {},
            "full_score": (hs_rows_map.get(uid) or {}).get("score"),
            "fair_score": _fair.get(uid),
            "par":            (pars_map.get(uid) or {}).get("par"),
            "par_provisional": bool((pars_map.get(uid) or {}).get("provisional", True)),
            "net":            None if holds_map.get(uid) else (sg_map.get(uid) or {}).get("net"),
            "net_exact":      None if holds_map.get(uid) else (sg_map.get(uid) or {}).get("net_exact"),
            "strokes":        (sg_map.get(uid) or {}).get("bands") or {},
            "on_hold":        bool(holds_map.get(uid)),
            "level":    None,  # gamification layer removed; key kept for backwards-compat
            # If you've taunted this friend today, surface which kind (else None).
            "taunt_sent":   None if is_me else taunts_today.get(uid),
            # 7-day head-to-head tally vs the current user (null for self).
            "head_to_head": h2h,
        }

    _lt = _Tick()
    try:
        friends = frd.list_friends(user_id)
    except Exception:
        friends = []
    _lt.tick("friends")

    # Weekly engagement points for everyone in one batched pass (works for
    # non-wearable users too). _entry_for reads points_map from this scope.
    all_uids = [user_id] + [f["user_id"] for f in friends]
    try:
        points_map = lg.weekly_points(all_uids, today_str)
    except Exception:
        points_map = {}
    _lt.tick("points")

    # Weekly Health Span Score per person — latest snapshot from
    # weekly_healthspan_history within this week (Mon-anchored, same
    # convention as leagues.py). Batched: one query for everyone.
    # David 2026-08-18, task #187.
    try:
        _today_d = datetime.strptime(today_str, "%Y-%m-%d").date()
    except Exception:
        _today_d = datetime.now().date()
    _week_start = (_today_d - timedelta(days=_today_d.weekday())).isoformat()
    healthspan_map: dict[str, Optional[int]] = {uid: None for uid in all_uids}
    hs_rows_map: dict[str, dict] = {}
    _common_bands: list[str] = []
    pars_map: dict[str, dict] = {}
    sg_map: dict[str, dict] = {}
    holds_map: dict[str, bool] = {}
    _fair: dict[str, Optional[int]] = {}
    try:
        _db_hs = get_supabase()
        if _db_hs:
            hs_rows_map = lg.ensure_components(_db_hs, lg.latest_healthspan_rows(_db_hs, all_uids, _week_start), all_uids, today_str)
            _fair, _common_bands = lg.fair_scores(hs_rows_map)
            # Net League (2026-10-17): headline = full Health Span (gross);
            # ranking = net of par. Fair (shared-band) score kept for the math view.
            for uid_hs in all_uids:
                healthspan_map[uid_hs] = (hs_rows_map.get(uid_hs) or {}).get("score")
            pars_map = lg.compute_par(_db_hs, all_uids, _week_start)
            import strokes as _sg
            _t = datetime.strptime(today_str, "%Y-%m-%d").date()
            sg_map = _sg.for_users(all_uids, _t - timedelta(days=_t.weekday()), _t, live=True)
            holds_map = lg._league_holds(_db_hs, all_uids, today_str)
    except Exception:
        pass

    _lt.tick("healthspan+par")
    # Members in parallel (2026-11-03): eight sequential per-member reads
    # were 1.3 s of the Clubhouse; each member's reads are independent.
    from concurrent.futures import ThreadPoolExecutor
    _jobs = [(user_id, _display_name_for(user_id), True)] + \
            [(f["user_id"], f.get("name") or "Friend", False) for f in friends]
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(_jobs)))) as _ex:
        entries: list[dict] = list(_ex.map(lambda j: _entry_for(*j), _jobs))
    _lt.tick("entries")

    # Per-metric leader (David 2026-10-16: "you're giving Josh 3 medals
    # but all his data is from yesterday and my steps yesterday beat
    # his"). The old rule compared whatever each card was showing —
    # Josh's full day yesterday vs David's half day today. Medals now
    # compare the SAME calendar day only: the contest day for a metric
    # is the most recent day on which at least two people have a value,
    # and the winner is the best number on that day. A card showing a
    # different day's number can't win off it.
    def _leader(metric_key: str) -> tuple[Optional[str], Optional[str], list[str]]:
        try:
            today = datetime.strptime(today_str, "%Y-%m-%d").date()
        except Exception:
            today = datetime.now().date()
        # Steps and activity accumulate all day — Oura even publishes a
        # running activity score — so "today" is a partial for everyone
        # and never a fair contest. Judge them on the last COMPLETE day.
        # Sleep is finished once it's scored, so today counts for sleep.
        start = 1 if metric_key in ("steps", "activity") else 0
        for i in range(start, 7):
            d = (today - timedelta(days=i)).isoformat()
            scored = []
            for uid, days in per_day_by_uid.items():
                v = (days.get(d) or {}).get(metric_key)
                if v is not None and v > 0:
                    scored.append((uid, v))
            if len(scored) >= 2:
                best = max(v for _, v in scored)
                winners = [uid for uid, v in scored if v == best]
                # Tie → both are acknowledged (David 2026-10-27: "in a tie
                # both leaders should be acknowledged"). `leaders` keeps the
                # single-winner contract (None on a tie) for older clients;
                # `leader_ids` carries everyone who shares the top value.
                return (winners[0] if len(winners) == 1 else None), d, winners
        return None, None, []

    leaders, leader_dates, leader_ids = {}, {}, {}
    for _m in ("steps", "sleep", "activity"):
        leaders[_m], leader_dates[_m], leader_ids[_m] = _leader(_m)

    # Default sort (task #187): Weekly Health Span Score first — the same
    # primary ranking the Weekly League uses (None sorts last). Engagement
    # points then steps as tiebreakers. Frontend can re-sort.
    entries.sort(key=lambda e: (
        -(e["net"] if e.get("net") is not None else -10_000),
        -(e["healthspan"] if e.get("healthspan") is not None else -1),
        -(e.get("points") or 0),
        -(e["steps"].get("value") or 0),
    ))

    # Community averages (David 2026-07-09): mean of each metric across
    # everyone in the leaderboard including the current user. Renders
    # as a top-of-list row so you can compare against the community
    # aggregate at a glance. Nulls (users without today's data) are
    # excluded from each metric independently — a friend without Oura
    # doesn't drag "steps" down.
    def _avg(metric_key: str) -> Optional[float]:
        vals = [e[metric_key].get("value") for e in entries
                if (e[metric_key].get("value") or 0) > 0]
        if not vals:
            return None
        return round(sum(vals) / len(vals), 1)

    community = {
        "steps":       {"value": _avg("steps"),    "n": sum(1 for e in entries if (e["steps"].get("value")    or 0) > 0)},
        "sleep":       {"value": _avg("sleep"),    "n": sum(1 for e in entries if (e["sleep"].get("value")    or 0) > 0)},
        "activity":    {"value": _avg("activity"), "n": sum(1 for e in entries if (e["activity"].get("value") or 0) > 0)},
        "points_avg":  round(
            sum(e.get("points") or 0 for e in entries) / max(1, len(entries)), 1
        ),
        "total_users": len(entries),
    }

    _lt.tick("leaders+averages")
    if _lt.total_ms() > 2000:
        log.warning("leaderboard slow for %s: %s", user_id[:12], _lt.report())
    _lb_timing = ({**_lt.report(), "errors": _lb_errors} if request.query_params.get("debug_timing") else None)
    return {
        "_timing": _lb_timing,
        "entries":   entries,
        "leaders":   leaders,
        "leader_dates": leader_dates,   # which calendar day each medal was decided on
        "leader_ids": leader_ids,       # everyone sharing the top value (ties → 2+)
        "common_bands": _common_bands,  # Health Span bands every scored player shares
        "community": community,
        "date":      today_str,
    }


@app.post("/api/friends/cheer/{friend_user_id}")
async def cheer_friend(friend_user_id: str, request: Request):
    """Send a taunt to a friend. Body: { kind?: "cheer"|"catch_me"|"race_me"|"slow_today" }.
    Defaults to cheer for backwards compatibility. Dedup is one taunt per
    (you, target, today) total — pick one kind per day per friend.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    if user_id == friend_user_id:
        raise HTTPException(status_code=400, detail="cannot taunt yourself")

    # Parse optional body for the kind. Tolerate empty bodies (old clients).
    try:
        body = await request.json()
    except Exception:
        body = {}
    kind = (body.get("kind") or "cheer").lower()

    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo  # type: ignore
    today_str = datetime.now(tz=ZoneInfo("America/New_York")).date().isoformat()

    # Resolve names for nicer event payloads.
    me_name = _display_name_for(user_id)
    try:
        friends = frd.list_friends(user_id)
    except Exception:
        friends = []
    target_name = "Friend"
    for f in friends:
        if f["user_id"] == friend_user_id:
            target_name = f.get("name") or "Friend"
            break

    row = frd.send_taunt(user_id, friend_user_id, me_name, target_name, today_str, kind=kind)
    return {"ok": bool(row), "cheered_user_id": friend_user_id, "kind": kind, "event": row}


# ── Notification inbox ───────────────────────────────────────────────────────
# Aggregates "things that happened involving you" from four sources:
#   1. DMs received (dm_messages where recipient_id = me)
#   2. Taunts received (activity_events with payload.target_user_id = me)
#   3. Comments on your events (event_comments on activity_events you authored)
#   4. Reactions on your events (event_reactions on your activity_events)
#
# Unread state is derived from user_profiles.notifications_last_read_at —
# anything created after that timestamp counts as unread. POST to mark-read
# sets the timestamp to now.

@app.get("/api/notifications")
def list_notifications(request: Request, limit: int = 40):
    """Return recent social events involving the current user, plus unread count."""
    session = _require_session(request)
    user_id = session["user_id"]
    db = get_supabase()
    if not db:
        return {"notifications": [], "unread_count": 0}

    # Resolve last_read_at; default to epoch if never set.
    try:
        prof_res = (
            db.table("user_profiles")
            .select("notifications_last_read_at")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        last_read = (prof_res.data or [{}])[0].get("notifications_last_read_at")
    except Exception:
        last_read = None
    last_read = last_read or "1970-01-01T00:00:00+00:00"

    items: list[dict] = []
    cutoff = (datetime.now(tz=timezone.utc) - timedelta(days=14)).isoformat()
    limit  = min(max(limit, 1), 100)

    # 1. DMs received
    try:
        dms = (
            db.table("dm_messages")
            .select("id, sender_id, text, created_at")
            .eq("recipient_id", user_id)
            .gte("created_at", cutoff)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        sender_ids = list({r["sender_id"] for r in (dms.data or [])})
        sender_names = frd._names_for(db, sender_ids) if sender_ids else {}
        for r in (dms.data or []):
            items.append({
                "id":         f"dm-{r['id']}",
                "kind":       "dm",
                "actor_id":   r["sender_id"],
                "actor_name": sender_names.get(r["sender_id"]) or "Friend",
                "preview":    (r.get("text") or "")[:120],
                "created_at": r["created_at"],
            })
    except Exception:
        pass

    # 2. Taunts received (cheer event_type with target_user_id = me)
    try:
        taunts = (
            db.table("activity_events")
            .select("id, user_id, user_name, payload, created_at")
            .eq("event_type", "cheer")
            .filter("payload->>target_user_id", "eq", user_id)
            .gte("created_at", cutoff)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        for r in (taunts.data or []):
            p = r.get("payload") or {}
            kind = p.get("kind") or "cheer"
            items.append({
                "id":         f"taunt-{r['id']}",
                "kind":       f"taunt:{kind}",
                "actor_id":   r["user_id"],
                "actor_name": r.get("user_name") or "Friend",
                "preview":    "",
                "created_at": r["created_at"],
            })
    except Exception:
        pass

    # 3. Comments on your events
    try:
        # First find your events
        my_events = (
            db.table("activity_events")
            .select("id")
            .eq("user_id", user_id)
            .gte("created_at", cutoff)
            .execute()
        )
        my_event_ids = [r["id"] for r in (my_events.data or [])]
        if my_event_ids:
            cmts = (
                db.table("event_comments")
                .select("id, event_id, user_id, user_name, text, created_at")
                .in_("event_id", my_event_ids)
                .neq("user_id", user_id)
                .gte("created_at", cutoff)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            commenter_ids = list({r["user_id"] for r in (cmts.data or [])})
            commenter_names = frd._names_for(db, commenter_ids) if commenter_ids else {}
            for r in (cmts.data or []):
                items.append({
                    "id":         f"comment-{r['id']}",
                    "kind":       "comment",
                    "actor_id":   r["user_id"],
                    "actor_name": commenter_names.get(r["user_id"]) or r.get("user_name") or "Friend",
                    "preview":    (r.get("text") or "")[:120],
                    "event_id":   r.get("event_id"),
                    "created_at": r["created_at"],
                })

            # 4. Reactions on your events
            reacts = (
                db.table("event_reactions")
                .select("id, event_id, user_id, emoji, created_at")
                .in_("event_id", my_event_ids)
                .neq("user_id", user_id)
                .gte("created_at", cutoff)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            reactor_ids = list({r["user_id"] for r in (reacts.data or [])})
            reactor_names = frd._names_for(db, reactor_ids) if reactor_ids else {}
            for r in (reacts.data or []):
                items.append({
                    "id":         f"react-{r['id']}",
                    "kind":       "reaction",
                    "actor_id":   r["user_id"],
                    "actor_name": reactor_names.get(r["user_id"]) or "Friend",
                    "preview":    r.get("emoji") or "",
                    "event_id":   r.get("event_id"),
                    "created_at": r["created_at"],
                })
    except Exception:
        pass

    # Sort by created_at desc and cap
    items.sort(key=lambda x: x["created_at"], reverse=True)
    items = items[:limit]

    # Mark unread state per item
    unread_count = 0
    for it in items:
        it["unread"] = it["created_at"] > last_read
        if it["unread"]:
            unread_count += 1

    return {"notifications": items, "unread_count": unread_count}


@app.post("/api/notifications/mark-read")
def mark_notifications_read(request: Request):
    """Set the user's notifications_last_read_at to now."""
    session = _require_session(request)
    user_id = session["user_id"]
    db = get_supabase()
    if not db:
        return {"ok": False}
    try:
        db.table("user_profiles").upsert(
            {
                "user_id":                     user_id,
                "notifications_last_read_at":  datetime.now(tz=timezone.utc).isoformat(),
            },
            on_conflict="user_id",
        ).execute()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/friends/dm/{friend_user_id}")
def get_dm_thread(friend_user_id: str, request: Request, limit: int = 100):
    """Return the DM thread between you and a specific friend, oldest first.
    Only the two participants can read — enforced inside frd.list_dm via
    the friendship check.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return {"messages": frd.list_dm(user_id, friend_user_id, limit=min(max(limit, 1), 200))}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/friends/dm/{friend_user_id}")
async def post_dm(friend_user_id: str, request: Request):
    """Send a DM to a friend. Body: { text }."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    try:
        return frd.send_dm(user_id, friend_user_id, text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/friends/events/{event_id}/comments")
def list_event_comments(event_id: str, request: Request):
    """Recent comments on a Pulse event (oldest-first)."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return {"comments": frd.list_event_comments(event_id, user_id)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/friends/events/{event_id}/comments")
async def post_event_comment(event_id: str, request: Request):
    """Post a comment on a Pulse event. Body: { text }."""
    session = _require_session(request)
    user_id = session["user_id"]
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    try:
        return frd.post_event_comment(
            event_id,
            user_id,
            _display_name_for(user_id),
            text,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Apple Health ──────────────────────────────────────────────────────────────

@app.get("/api/apple-health/key")
async def get_apple_health_key(request: Request):
    """Return (or create) the user's Apple Health API key."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        key = ah.get_or_create_key(user_id)
        return {"api_key": key}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/apple-health/status")
async def apple_health_status(request: Request):
    """Connection + freshness status for the AH integration.

    Powers the /connect page's "Test sync" affordance and any "connected · last
    sync N hours ago" indicator. Distinguishes between three states: never
    synced (connected=False), recently synced (last_sync_at within ~36h), and
    stale (older). Also returns the number of days with at least one metric
    recorded, so users see "14 days of data" as confirmation it's working.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        db = get_supabase()
        if not db:
            return {"connected": False, "last_sync_at": None, "days_synced": 0, "latest_date": None}
        # Most-recent updated_at across all of this user's daily rows.
        last_res = (
            db.table("apple_health_daily")
            .select("date, updated_at")
            .eq("user_id", user_id)
            .order("updated_at", desc=True)
            .limit(1)
            .execute()
        )
        rows = last_res.data or []
        if not rows:
            return {"connected": False, "last_sync_at": None, "days_synced": 0, "latest_date": None}
        # Distinct days with data. Cheap count using head=True semantics.
        count_res = (
            db.table("apple_health_daily")
            .select("date", count="exact")
            .eq("user_id", user_id)
            .execute()
        )
        days_synced = count_res.count or len(count_res.data or [])
        return {
            "connected":    True,
            "last_sync_at": rows[0].get("updated_at"),
            "latest_date":  rows[0].get("date"),
            "days_synced":  days_synced,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/manual-log")
async def manual_log(request: Request):
    """User-typed daily values for users without a connected device.

    Body: { date?: "YYYY-MM-DD" (default today, user-local from client),
            steps?, sleep_hours?, weight_lbs?, weight_kg?, resting_hr?, hrv?,
            active_calories?, body_fat_percentage?, vo2_max? }
    Any missing/null field is skipped — partial logs are fine ("just my steps
    today" is a valid submission).

    Writes through to both:
      1. device_readings (source = "manual") — the new unified store
      2. apple_health_daily — so the existing dashboard read paths surface the
         data immediately. When we switch reads to device_readings this second
         write becomes redundant and we can drop it.
    """
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    date_str = (body.get("date") or "").strip() or _user_local_today_iso(request)
    if not _valid_ymd(date_str):
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

    # Whitelist + light coercion. Anything not here is ignored.
    NUMERIC_KEYS = {
        "steps", "sleep_hours", "weight_lbs", "weight_kg", "resting_hr", "hrv",
        "active_calories", "body_fat_percentage", "vo2_max", "respiratory_rate",
        "spo2", "blood_pressure_systolic", "blood_pressure_diastolic",
    }
    cleaned: dict = {}
    for k in NUMERIC_KEYS:
        if k in body and body[k] not in (None, ""):
            try:
                cleaned[k] = float(body[k])
            except (TypeError, ValueError):
                pass
    if not cleaned:
        raise HTTPException(status_code=400, detail="At least one metric value is required")

    # 1. Canonical write path — same `sync_day` the Shortcut/HAE uses. It
    #    converts weight_lbs → weight_kg and writes apple_health_daily. As a
    #    side effect (since the recent dual-write was added) it also writes
    #    to device_readings as source="apple_health" — but we want "manual"
    #    attribution for these values, so we'll fix that up below.
    payload = dict(cleaned)
    payload["date"] = date_str
    ah.sync_day(user_id, payload)

    # 2. Re-attribute the just-written readings to source="manual" in the
    #    unified table. (device_readings is keyed by source, so the
    #    apple_health rows from sync_day's dual-write are separate rows; we
    #    just add the manual rows alongside them, with manual ranked lowest
    #    by the resolver so they don't beat real device data.)
    try:
        import device_readings as _dr
        # Convert weight_lbs → kg for the manual write so the metric is uniform.
        manual_values: dict = {}
        if "weight_lbs" in cleaned and "weight_kg" not in cleaned:
            manual_values["weight_kg"] = round(cleaned["weight_lbs"] * 0.453592, 2)
        for key, metric_unit in {
            "steps":                   ("steps",                  "count"),
            "sleep_hours":             ("sleep_hours",            "hours"),
            "active_calories":         ("active_calories",        "kcal"),
            "resting_hr":              ("resting_hr",             "bpm"),
            "hrv":                     ("hrv",                    "ms"),
            "weight_kg":               ("weight_kg",              "kg"),
            "vo2_max":                 ("vo2_max",                "ml/kg/min"),
            "respiratory_rate":        ("respiratory_rate",       "breaths/min"),
            "body_fat_percentage":     ("body_fat_pct",           "pct"),
            "spo2":                    ("spo2",                   "pct"),
            "blood_pressure_systolic": ("blood_pressure_systolic","mmHg"),
            "blood_pressure_diastolic":("blood_pressure_diastolic","mmHg"),
        }.items():
            if key in cleaned:
                metric, unit = metric_unit
                _dr.upsert_reading(user_id, "manual", metric, date_str, cleaned[key], unit)
        for metric, value in manual_values.items():
            _dr.upsert_reading(user_id, "manual", metric, date_str, value, "kg")
    except Exception:
        pass

    return {"status": "ok", "date": date_str, "fields_logged": list(cleaned.keys())}


@app.post("/api/apple-health/sync")
async def apple_health_sync(request: Request):
    """
    Receive a JSON payload from iOS Shortcut.
    Auth: X-AH-Key header (the per-user static API key).
    No session cookie needed — Shortcuts can't handle cookies.
    """
    api_key = request.headers.get("X-AH-Key", "")
    if not api_key:
        raise HTTPException(status_code=401, detail="Missing X-AH-Key header")

    user_id = ah.resolve_user_by_key(api_key)
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid API key")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    try:
        stored = ah.sync_day(user_id, body)
        return {"ok": True, "stored": stored}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/apple-health/data")
async def get_apple_health_data(request: Request, days: int = 30):
    """Return recent Apple Health data for the current user."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        return ah.get_summary(user_id, days=days)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/apple-health/workouts")
async def apple_health_import_workouts(request: Request):
    """HKWorkout records → training_workouts events (2026-10-30). Posted
    by the foreground HealthKit sync and by BackgroundHealthSync after
    each daily post. Idempotent on the HealthKit UUID."""
    session = _require_session(request)
    user_id = session["user_id"]
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    workouts = body.get("workouts") or []
    if not isinstance(workouts, list):
        raise HTTPException(status_code=400, detail="`workouts` must be a list")
    workouts = workouts[:500]
    _src = request.headers.get("X-BackNine-Sync-Source", "foreground")
    n = trn.import_apple_health_workouts(user_id, workouts)
    log.info("apple health workouts: user=%s source=%s received=%d imported=%d", user_id[:12], _src, len(workouts), n)
    return {"imported": n, "received": len(workouts)}


@app.post("/api/apple-health/import-aggregated")
async def apple_health_import_aggregated(request: Request):
    """Import pre-aggregated Apple Health daily rows. The browser
    parses the export.xml locally (see frontend/src/lib/appleHealthParser.ts)
    and posts a small JSON blob of already-aggregated daily metrics.
    Backend just batch-upserts.

    David 2026-07-30: Render was 502ing on the 194 MB upload path
    because request timeout < upload time. Moving the parse client-
    side eliminates the big transfer — we now receive ~200 KB instead
    of ~200 MB.

    Body: {
      "daily": {
        "2026-07-15": {"steps": 8432, "hrv": 45.3, ...},
        ...
      },
      "since_date": "2026-05-01"  // optional filter
    }
    """
    session = _require_session(request)
    user_id = session["user_id"]

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    daily: dict = body.get("daily") or {}
    if not isinstance(daily, dict):
        raise HTTPException(status_code=400, detail="`daily` must be an object keyed by date")
    since_date = body.get("since_date")

    if not daily:
        return {
            "days_imported": 0, "earliest_date": None, "latest_date": None,
            "metrics_seen": [], "skipped_days": 0,
        }

    import apple_health as ah
    dates_all = sorted(daily.keys())
    dates = [d for d in dates_all if not since_date or d >= since_date]
    skipped = len(dates_all) - len(dates)
    metrics_seen: set = set()
    # Who synced: "backnine-ios-bgsync" = HealthKit background delivery
    # (2026-10-14), otherwise the foreground JS sync. Lets Render logs
    # answer "is Chris's phone syncing on its own?" in one grep.
    _sync_source = request.headers.get("X-BackNine-Sync-Source", "foreground")
    log.info("apple health import: user=%s source=%s days=%d", user_id[:12], _sync_source, len(dates))
    # Durable record (Chris 2026-10-27, "18 hours behind"): so "is iOS
    # waking his phone in the background?" is a query, not a log search.
    try:
        get_supabase().table("app_events").insert({
            "user_id": user_id, "event": "ah_sync",
            "meta": {"source": _sync_source, "days": len(dates), "latest": dates[-1] if dates else None},
        }).execute()
    except Exception:
        pass

    from datetime import datetime as _dt
    now_iso = _dt.utcnow().isoformat()
    rows: list[dict] = []
    for date_iso in dates:
        payload = daily[date_iso] or {}
        if not isinstance(payload, dict):
            continue
        metrics_seen.update(payload.keys())
        row = {"user_id": user_id, "date": date_iso, "updated_at": now_iso}
        for field in ah.FIELDS:
            if field in payload and payload[field] is not None:
                try:
                    val = float(payload[field])
                    row[field] = int(round(val)) if field in ah.INTEGER_FIELDS else round(val, 2)
                except (TypeError, ValueError):
                    pass
        for field in ah.STRING_FIELDS:
            v = payload.get(field)
            if isinstance(v, str) and 10 <= len(v) <= 40:
                row[field] = v
        rows.append(row)

    if not rows:
        return {
            "days_imported": 0, "earliest_date": None, "latest_date": None,
            "metrics_seen": sorted(metrics_seen), "skipped_days": skipped,
        }

    sb = ah._sb()
    written = 0
    batch_errors: list[str] = []
    BATCH = 500
    try:
        import readcache
        readcache.invalidate(user_id)
    except Exception:
        pass
    # Upsert per column-shape (2026-11-20). A bulk upsert whose rows carry
    # different keys writes NULL for every key a row lacks — and the quick
    # sync sends 30 days of rows where only the last 7 have steps and the
    # last 14 have sleep, so each one ERASED steps older than a week and
    # sleep older than two (Chris: every day before Nov 11 blank). Rows
    # with the same keys go together; nothing a row didn't send is touched.
    _by_shape: dict[tuple, list[dict]] = {}
    for _r in rows:
        _by_shape.setdefault(tuple(sorted(_r.keys())), []).append(_r)
    _chunks = [grp[j:j + BATCH] for grp in _by_shape.values() for j in range(0, len(grp), BATCH)]
    for i, chunk in enumerate(_chunks):
        if set(chunk[0].keys()) <= {"user_id", "date", "updated_at"}:
            continue   # nothing but a timestamp — don't touch the day
        try:
            sb.table("apple_health_daily").upsert(chunk, on_conflict="user_id,date").execute()
            written += len(chunk)
        except Exception as e:
            msg = f"batch {i} ({len(chunk)} rows) failed: {e}"
            log.exception("apple_health import-aggregated %s", msg)
            batch_errors.append(msg[:400])
            if i == 0:
                break

    if written == 0 and batch_errors:
        raise HTTPException(status_code=500, detail=f"Wrote 0 rows. First error: {batch_errors[0]}")

    # New-member par (2026-10-17): a first sync brings 90 days of history.
    # Backfill Health Span scores for the last 35 so the League has a par
    # for them immediately. Cheap no-op once the rows exist.
    try:
        if len(dates) >= 7:
            _schedule_healthspan_backfill(user_id, delay_s=5)
    except Exception:
        pass

    # ── Mirror BP days into blood_pressure_log (David 2026-08-25) ────────
    # Withings cuff → Apple Health → HealthKit sync now carries BP, but
    # the BP card / Doctor's Report / escalation rules read
    # blood_pressure_log, not apple_health_daily. Copy any day that has
    # both values; bp.upsert_apple_health_reading dedupes per (user, day)
    # and never touches manual entries. Best-effort — BP mirroring must
    # never fail the import.
    bp_mirrored = 0
    try:
        import bp as _bp
        for row in rows:
            _s = row.get("blood_pressure_systolic")
            _d = row.get("blood_pressure_diastolic")
            if _s is not None and _d is not None:
                if _bp.upsert_apple_health_reading(user_id, row["date"], _s, _d):
                    bp_mirrored += 1
    except Exception:
        log.exception("BP mirror from apple_health import failed for %s", user_id)

    return {
        "days_imported":     written,
        "earliest_date":     dates[0] if dates else None,
        "latest_date":       dates[-1] if dates else None,
        "metrics_seen":      sorted(metrics_seen),
        "skipped_days":      skipped,
        "batch_error_count": len(batch_errors),
        "bp_days_mirrored":  bp_mirrored,
    }


@app.post("/api/apple-health/import-xml")
async def apple_health_import_xml(
    request: Request,
    file: UploadFile = File(...),
    since_date: Optional[str] = None,
):
    """RETIRED 2026-07-30.

    Was: multipart upload of Apple's export.zip/xml, server-side parse.
    Killed because Render was OOM-crashing on multi-hundred-MB uploads
    — file.read() loads the whole payload into RAM, then iterparse
    holds the aggregated dict, easily blowing past a 512 MB dyno.

    Replaced by POST /api/apple-health/import-aggregated where the
    browser parses locally (see frontend/src/lib/appleHealthParser.ts)
    and posts a ~200 KB pre-aggregated JSON.

    Hard-cap the accepted file size at 5 MB so any accidental hits
    against this endpoint fail fast without touching Render's memory
    budget. Anyone still calling this gets a clear pointer to the
    replacement.
    """
    _require_session(request)
    # Refuse anything meaningfully large — reading the payload at all
    # would defeat the purpose of retiring this path.
    cl = request.headers.get("content-length")
    if cl and int(cl) > 5 * 1024 * 1024:
        raise HTTPException(
            status_code=410,
            detail="This endpoint is retired. Update your client — Apple "
                   "Health imports now parse in the browser and POST to "
                   "/api/apple-health/import-aggregated instead."
        )
    raise HTTPException(
        status_code=410,
        detail="This endpoint is retired. Update your client — Apple "
               "Health imports now parse in the browser and POST to "
               "/api/apple-health/import-aggregated instead."
    )


@app.get("/api/debug/sleep")
async def debug_sleep(request: Request):
    """
    Returns raw parsed sleep data so we can diagnose date mismatches.
    Shows the last 5 days of smm, slm, and what anchor/t_sm resolve to.
    """
    session = _require_session(request)
    user_id = session["user_id"]

    # Resolve Oura token (same logic as dashboard)
    if not session.get("access_token"):
        db = get_supabase()
        if db:
            try:
                res = (db.table("wearable_connections")
                    .select("access_token, refresh_token, expires_at")
                    .eq("user_id", user_id).eq("provider", "oura").execute())
                rows = res.data or []
                if rows:
                    session = {**session, **rows[0]}
            except Exception:
                pass

    if not session.get("access_token"):
        raise HTTPException(status_code=400, detail="No Oura token found for this user")

    access_token, _ = await _ensure_valid_token(session)

    raw = await fetch_all(access_token, days=7)
    rm, slm, am, smm = parse_oura_data(raw)

    today_d       = _user_local_today(request)
    today_str     = today_d.isoformat()
    yesterday_str = (today_d - timedelta(days=1)).isoformat()

    if slm.get(today_str):
        anchor = today_str
    elif slm.get(yesterday_str):
        anchor = yesterday_str
    elif slm:
        anchor = sorted(slm)[-1]
    else:
        anchor = today_str

    anchor_bedtime = (datetime.strptime(anchor, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    t_sm = smm.get(anchor, {})

    def fmt_hrs(s):
        if not s:
            return None
        total = s.get("total")
        return round(total / 3600, 2) if total else None

    return {
        "today":           today_str,
        "anchor":          anchor,
        "anchor_bedtime":  anchor_bedtime,
        "smm_keys":        sorted(smm.keys()),
        "slm_keys":        sorted(slm.keys()),
        "smm_anchor":      smm.get(anchor),
        "smm_anchor_prev": smm.get(anchor_bedtime),
        "t_sm_resolved":   t_sm,
        "t_sm_hours":      fmt_hrs(t_sm),
        "last5_smm": {
            d: {**smm[d], "hours": fmt_hrs(smm[d])}
            for d in sorted(smm.keys())[-5:]
        },
        "last5_slm": {
            d: slm[d] for d in sorted(slm.keys())[-5:]
        },
        "raw_sleep_sessions": raw.get("sleepDetail", {}).get("data", [])[-5:],
    }


# ── dev entrypoint ────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
