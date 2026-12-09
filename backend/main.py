import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .db import DatabaseConfigError, Transcription, get_db, ping
from .live import MODEL, build_config, detect_language

log = logging.getLogger("stt")

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
IS_VERCEL = bool(os.getenv("VERCEL"))

# .env is optional: it is only a local-development convenience. In production
# (Vercel) the variables come from the dashboard, so a missing file or a missing
# python-dotenv must never be fatal.
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
except Exception:  # noqa: BLE001
    pass


def env(name: str, default: str = "") -> str:
    """Read an env var, trimming whitespace and accidental wrapping quotes."""
    value = (os.getenv(name) or default).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


app = FastAPI(title="Real-Time Multilingual Speech-to-Text")


# ---------- Clean JSON errors (never an HTML/plain-text 500) ----------
@app.exception_handler(DatabaseConfigError)
async def _db_config_error(_: Request, exc: DatabaseConfigError):
    return JSONResponse(status_code=503, content={"error": "database_config", "detail": str(exc)})


@app.exception_handler(SQLAlchemyError)
async def _db_error(_: Request, exc: SQLAlchemyError):
    log.exception("database error")
    detail = str(getattr(exc, "orig", exc)).strip().splitlines()[0][:300]
    return JSONResponse(
        status_code=503,
        content={"error": "database_unavailable", "detail": f"Database error: {detail}"},
    )


@app.exception_handler(Exception)
async def _unhandled(_: Request, exc: Exception):
    log.exception("unhandled error")
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "detail": f"{type(exc).__name__}: {str(exc)[:300]}"},
    )


# ---------- Schemas ----------
class TranscriptionIn(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    content: str = ""
    language_detected: Optional[str] = None


class TranscriptionUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    content: Optional[str] = None
    language_detected: Optional[str] = None


class TranscriptionOut(BaseModel):
    id: int
    title: str
    content: str
    language_detected: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ---------- CRUD ----------
def _env_report() -> dict:
    return {
        "DATABASE_URL": bool(env("DATABASE_URL")),
        "GEMINI_API_KEY": bool(env("GEMINI_API_KEY")),
        "WS_PUBLIC_URL": bool(env("WS_PUBLIC_URL")),
    }


@app.get("/api/health")
def health(db: bool = False):
    """Liveness + configuration report. Add ?db=1 to also test the database."""
    env_ok = _env_report()
    body: dict = {
        "status": "ok",
        "runtime": "vercel" if IS_VERCEL else "server",
        "model": MODEL,
        "gemini_configured": env_ok["GEMINI_API_KEY"],
        "env": env_ok,
        "frontend_found": (FRONTEND / "index.html").is_file(),
    }
    missing = [k for k in ("DATABASE_URL", "GEMINI_API_KEY") if not env_ok[k] and (k != "DATABASE_URL" or IS_VERCEL)]
    if missing:
        body["status"] = "degraded"
        body["missing_env"] = missing
    if db:
        try:
            ping()
            body["database"] = "ok"
        except DatabaseConfigError as exc:
            body.update(status="degraded", database="misconfigured", database_detail=str(exc))
        except Exception as exc:  # noqa: BLE001
            body.update(status="degraded", database="unreachable", database_detail=str(exc).splitlines()[0][:300])
    return body


@app.get("/api/config")
def client_config():
    """Tells the frontend where (and whether) the Gemini Live WebSocket is available.

    Vercel serverless functions cannot accept WebSocket upgrades, so on Vercel the
    socket must live on another host (Render/Railway/Fly, using the Dockerfile) and
    be advertised through WS_PUBLIC_URL, e.g. wss://my-stt.onrender.com/ws/transcribe
    """
    ws_url = env("WS_PUBLIC_URL")
    supported = bool(ws_url) or not IS_VERCEL
    return {
        "websocket_supported": supported,
        "ws_url": ws_url or None,  # None => same origin: /ws/transcribe
        "reason": None
        if supported
        else "Vercel serverless functions do not support WebSockets. Set WS_PUBLIC_URL to a "
        "WebSocket-capable host, or use the Browser Web Speech engine.",
    }


@app.get("/api/transcriptions", response_model=list[TranscriptionOut])
def list_transcriptions(q: str = "", db: Session = Depends(get_db)):
    stmt = select(Transcription).order_by(Transcription.created_at.desc())
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Transcription.title.ilike(like), Transcription.content.ilike(like)))
    return db.scalars(stmt).all()


@app.get("/api/transcriptions/{item_id}", response_model=TranscriptionOut)
def get_transcription(item_id: int, db: Session = Depends(get_db)):
    item = db.get(Transcription, item_id)
    if not item:
        raise HTTPException(404, "Transcription not found")
    return item


@app.post("/api/transcriptions", response_model=TranscriptionOut, status_code=201)
def create_transcription(body: TranscriptionIn, db: Session = Depends(get_db)):
    content = body.content.strip()
    if not content:
        raise HTTPException(400, "Transcript is empty")
    title = (body.title or "").strip() or f"Transcription {datetime.now():%Y-%m-%d %H:%M}"
    item = Transcription(
        title=title,
        content=content,
        language_detected=body.language_detected or detect_language(content),
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@app.put("/api/transcriptions/{item_id}", response_model=TranscriptionOut)
def update_transcription(item_id: int, body: TranscriptionUpdate, db: Session = Depends(get_db)):
    item = db.get(Transcription, item_id)
    if not item:
        raise HTTPException(404, "Transcription not found")
    if body.title is not None:
        if not body.title.strip():
            raise HTTPException(400, "Title cannot be empty")
        item.title = body.title.strip()
    if body.content is not None:
        item.content = body.content
        item.language_detected = body.language_detected or detect_language(body.content)
    elif body.language_detected:
        item.language_detected = body.language_detected
    db.commit()
    db.refresh(item)
    return item


@app.delete("/api/transcriptions/{item_id}", status_code=204)
def delete_transcription(item_id: int, db: Session = Depends(get_db)):
    item = db.get(Transcription, item_id)
    if not item:
        raise HTTPException(404, "Transcription not found")
    db.delete(item)
    db.commit()


# ---------- Live transcription WebSocket ----------
@app.websocket("/ws/transcribe")
async def ws_transcribe(ws: WebSocket):
    """Browser sends 16 kHz 16-bit mono PCM binary frames; text 'stop' ends the stream.
    Server replies with JSON: ready | transcript(text) | turn_complete | error(message) | done."""
    allowed = [o.strip().rstrip("/") for o in env("WS_ALLOWED_ORIGINS").split(",") if o.strip()]
    origin = (ws.headers.get("origin") or "").rstrip("/")
    if allowed and origin not in allowed:
        await ws.close(code=1008)  # policy violation: origin not allowed
        return

    await ws.accept()
    api_key = env("GEMINI_API_KEY")
    if not api_key:
        await ws.send_json({"type": "error", "message": "GEMINI_API_KEY is not configured on the server."})
        await ws.close()
        return

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        async with client.aio.live.connect(model=MODEL, config=build_config()) as session:
            await ws.send_json({"type": "ready"})

            async def upstream():
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
                    if msg.get("bytes"):
                        await session.send_realtime_input(
                            audio=types.Blob(data=msg["bytes"], mime_type="audio/pcm;rate=16000")
                        )
                    elif msg.get("text") == "stop":
                        await session.send_realtime_input(audio_stream_end=True)
                        await asyncio.sleep(2)  # let trailing transcript chunks arrive
                        return

            async def downstream():
                while True:  # receive() ends each turn; loop to keep listening
                    async for resp in session.receive():
                        sc = resp.server_content
                        if not sc:
                            continue
                        tr = sc.input_transcription
                        if tr and tr.text:
                            await ws.send_json({"type": "transcript", "text": tr.text})
                        if sc.turn_complete:
                            await ws.send_json({"type": "turn_complete"})

            tasks = [asyncio.create_task(upstream()), asyncio.create_task(downstream())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                if t.exception():
                    raise t.exception()
            await ws.send_json({"type": "done"})
    except Exception as exc:  # surface quota / auth / model errors to the UI
        try:
            await ws.send_json({"type": "error", "message": str(exc)[:300]})
        except Exception:
            pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass


# ---------- Frontend ----------
# check_dir=False: a missing frontend/ folder must not crash the app at import time.
app.mount("/static", StaticFiles(directory=FRONTEND, check_dir=False), name="static")


@app.get("/", include_in_schema=False)
def index():
    page = FRONTEND / "index.html"
    if not page.is_file():
        return JSONResponse(
            status_code=500,
            content={
                "error": "frontend_missing",
                "detail": f"{page.name} was not bundled with the deployment. "
                'Check that vercel.json has "includeFiles": "frontend/**".',
            },
        )
    return FileResponse(page)
