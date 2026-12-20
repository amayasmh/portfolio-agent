import os
import time
import asyncio
from collections import defaultdict, deque
from datetime import datetime, timezone

from dotenv import load_dotenv
load_dotenv("portfolio_agent/.env")   # charge la clé AVANT les imports ADK/genai

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from google.genai import errors as genai_errors
from google.cloud import bigquery

from portfolio_agent.agent import make_agent


# ---------- Logging BigQuery ----------
BQ_TABLE = os.environ.get("BQ_TABLE", "")   # vide = logging désactivé (dev local)
bq_client = bigquery.Client() if BQ_TABLE else None

async def log_event(**fields):
    """Insertion fire-and-forget : ne bloque jamais, ne casse jamais le chat."""
    if not bq_client:
        return
    row = {"ts": datetime.now(timezone.utc).isoformat(), **fields}
    try:
        errors = await asyncio.to_thread(bq_client.insert_rows_json, BQ_TABLE, [row])
        if errors:
            print(f"BQ insert errors: {errors}")
    except Exception as e:
        print(f"BQ logging failed: {e}")


# ---------- Cascade de modèles ----------
MODEL_CHAIN = [
    m.strip()
    for m in os.environ.get("MODEL_CHAIN", "gemini-3.5-flash-lite,gemini-3.5-flash").split(",")
    if m.strip()
]

# Codes HTTP qui déclenchent le passage au modèle suivant
# 404 = modèle déprécié, 429 = quota, 500/503/504 = surcharge ou panne côté Google
CASCADE_CODES = {404, 429, 500, 503, 504}

# Temps max accordé à chaque modèle. Le widget abandonne à 25 s :
# 3 modèles x 7 s = 21 s tient dans le budget.
MODEL_TIMEOUT_S = float(os.environ.get("MODEL_TIMEOUT_S", "7"))

APP_NAME = "portfolio_agent"
session_service = InMemorySessionService()
runners = [
    (m, Runner(agent=make_agent(m), app_name=APP_NAME, session_service=session_service))
    for m in MODEL_CHAIN
]


def model_error_code(exc):
    """Retrouve le code HTTP d'une erreur Gemini, même enveloppée par ADK.

    ADK lève une DynamicNodeFailError dont le message ne contient pas le code :
    on remonte la chaîne d'exceptions jusqu'à l'APIError de google-genai.
    """
    seen, texts = set(), []
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, genai_errors.APIError):   # parent de ClientError ET ServerError
            return exc.code
        texts.append(str(exc))
        exc = exc.__cause__ or exc.__context__
    # Filet de sécurité si ADK ne chaîne pas l'exception d'origine
    blob = " ".join(texts)
    if "RESOURCE_EXHAUSTED" in blob or "429" in blob:
        return 429
    if "UNAVAILABLE" in blob or "503" in blob:
        return 503
    if "404" in blob or "NOT_FOUND" in blob:
        return 404
    return None


async def run_once(runner, sid, content):
    """Fait tourner l'agent sur un message et renvoie la réponse finale."""
    reply = ""
    async for event in runner.run_async(user_id=sid, session_id=sid, new_message=content):
        if event.is_final_response() and event.content and event.content.parts:
            reply = event.content.parts[0].text or ""
    return reply


# ---------- App + CORS ----------
app = FastAPI(title="portfolio-agent API")

# Accepte amayas.dev et www.amayas.dev, avec ou sans point final (FQDN absolu)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https://(www\.)?amayas\.dev\.?$",
    allow_methods=["POST"],
    allow_headers=["content-type"],
)


# ---------- Rate limiting par IP ----------
RATE_LIMIT, WINDOW_S = 10, 60
_hits: dict[str, deque] = defaultdict(deque)

def check_rate_limit(ip: str):
    q, now = _hits[ip], time.time()
    while q and now - q[0] > WINDOW_S:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        raise HTTPException(429, "Rate limit exceeded. Try again in a minute.")
    q.append(now)


# ---------- Entrées ----------
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=500)
    session_id: str = Field(min_length=8, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    lang: str = Field(default="", max_length=5)


# ---------- Endpoints ----------
@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/chat")
async def chat(body: ChatIn, request: Request):
    ip = (request.headers.get("x-forwarded-for") or request.client.host).split(",")[0].strip()
    t0 = time.monotonic()

    try:
        check_rate_limit(ip)
    except HTTPException:
        asyncio.create_task(log_event(
            session_id=body.session_id, lang=body.lang, question=body.message,
            status="rate_limited", latency_ms=0))
        raise

    sid = body.session_id
    session = await session_service.get_session(app_name=APP_NAME, user_id=sid, session_id=sid)
    if session is None:
        await session_service.create_session(app_name=APP_NAME, user_id=sid, session_id=sid)

    content = types.Content(role="user", parts=[types.Part(text=body.message)])

    last_error = None
    for i, (model_name, runner) in enumerate(runners):
        try:
            reply = await asyncio.wait_for(run_once(runner, sid, content), timeout=MODEL_TIMEOUT_S)
            asyncio.create_task(log_event(
                session_id=sid, lang=body.lang, question=body.message, answer=reply,
                model_used=model_name, cascade_index=i, status="ok",
                error_type=last_error,   # trace la panne du modèle précédent si bascule
                latency_ms=int((time.monotonic() - t0) * 1000)))
            return {"reply": reply, "model": model_name}

        except asyncio.TimeoutError:
            last_error = f"{model_name}: timeout {MODEL_TIMEOUT_S:g}s"
            print(f"Cascade: {last_error}")
            continue

        except Exception as e:
            code = model_error_code(e)
            if code in CASCADE_CODES:
                last_error = f"{model_name}: HTTP {code}"
                print(f"Cascade: {last_error}")
                continue
            asyncio.create_task(log_event(
                session_id=sid, lang=body.lang, question=body.message,
                model_used=model_name, cascade_index=i, status="error",
                error_type=f"{type(e).__name__}: {str(e)[:180]}",
                latency_ms=int((time.monotonic() - t0) * 1000)))
            raise HTTPException(500, "Agent error")

    print(f"All models exhausted. Last error: {last_error}")
    asyncio.create_task(log_event(
        session_id=sid, lang=body.lang, question=body.message,
        status="all_models_exhausted", error_type=(last_error or "")[:200],
        latency_ms=int((time.monotonic() - t0) * 1000)))
    raise HTTPException(503, "All models exhausted. Please try again later.")
