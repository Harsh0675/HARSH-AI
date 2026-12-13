import logging
import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.limits import RateLimiter
from backend.prompt import SYSTEM_PROMPT

load_dotenv()

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT / "frontend"
STATIC_DIR = FRONTEND_DIR / "static"

LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "")
MAX_HISTORY = max(1, int(os.getenv("MAX_HISTORY_MESSAGES", "30")))

ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.getenv("ALLOWED_ORIGINS", "https://harshnagar.me,https://www.harshnagar.me").split(",")
    if origin.strip()
]
MAX_USER_CHARS = 1000
MAX_HISTORY_CHARS = 12000
MAX_REPLY_TOKENS = 600
BUSY = "The assistant is unavailable right now. Please try again later."

limiter = RateLimiter(
    per_minute=int(os.getenv("RATE_PER_MINUTE", "10")),
    per_day=int(os.getenv("RATE_PER_DAY", "200")),
)
log = logging.getLogger("harsh-ai")

app = FastAPI(title="HARSH-AI")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field("", max_length=20000)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(..., min_length=1, max_length=500)


def origin_allowed(request: Request) -> bool:
    """Block other websites. Scripts can fake this, so the rate limits cover them."""
    origin = request.headers.get("origin")
    if not origin:
        return True
    return origin in ALLOWED_ORIGINS or urlsplit(origin).netloc == request.headers.get("host")


def visitor_id(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")


def trim_history(items: list[ChatMessage]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    total = 0
    for item in reversed(items[-MAX_HISTORY:]):
        if not item.content:
            continue
        total += len(item.content)
        if total > MAX_HISTORY_CHARS:
            break
        kept.append({"role": item.role, "content": item.content})
    return kept[::-1]


@app.get("/")
async def home():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/health")
async def health():
    configured = bool(LLM_API_KEY and LLM_MODEL)
    return {
        "ok": configured,
        "provider_configured": configured,
        "model": LLM_MODEL or None,
        "base_url": LLM_BASE_URL,
    }


@app.get("/api/config")
async def config():
    return {
        "configured": bool(LLM_API_KEY and LLM_MODEL),
        "model": LLM_MODEL,
        "base_url": LLM_BASE_URL,
        "max_history": MAX_HISTORY,
    }


@app.post("/api/chat")
async def chat(payload: ChatRequest, request: Request):
    if not origin_allowed(request):
        raise HTTPException(403, "This website is not allowed to use the chat.")
    if not LLM_API_KEY or not LLM_MODEL:
        raise HTTPException(500, BUSY)

    last = payload.messages[-1]
    if last.role == "user" and len(last.content) > MAX_USER_CHARS:
        raise HTTPException(422, f"Messages can be up to {MAX_USER_CHARS} characters.")
    if not limiter.allow(visitor_id(request)):
        raise HTTPException(429, "Too many messages. Please wait a minute and try again.")

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(trim_history(payload.messages))

    headers = {
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {
        "model": LLM_MODEL,
        "messages": messages,
        "stream": True,
        "temperature": 0.7,
        "max_tokens": MAX_REPLY_TOKENS,
    }

    async def stream():
        try:
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream(
                    "POST",
                    f"{LLM_BASE_URL}/chat/completions",
                    headers=headers,
                    json=body,
                ) as r:
                    if r.status_code >= 400:
                        detail = (await r.aread()).decode(errors="replace")
                        log.error("Provider returned %s: %s", r.status_code, detail)
                        yield f"data: ERROR: {BUSY}\n\n"
                        yield "data: [DONE]\n\n"
                        return

                    async for line in r.aiter_lines():
                        if not line:
                            continue
                        yield line + "\n\n"
        except Exception:
            log.exception("Chat stream failed")
            yield f"data: ERROR: {BUSY}\n\n"
            yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")
