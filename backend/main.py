import asyncio
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .db import Transcription, get_db, init_db
from .live import MODEL, build_config, detect_language

load_dotenv()
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"

app = FastAPI(title="Real-Time Multilingual Speech-to-Text")


@app.on_event("startup")
def startup() -> None:
    init_db()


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
@app.get("/api/health")
def health():
    return {"status": "ok", "model": MODEL, "gemini_configured": bool(os.getenv("GEMINI_API_KEY"))}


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
    await ws.accept()
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        await ws.send_json({"type": "error", "message": "GEMINI_API_KEY is not configured on the server."})
        await ws.close()
        return

    client = genai.Client(api_key=api_key)
    try:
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
app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")
