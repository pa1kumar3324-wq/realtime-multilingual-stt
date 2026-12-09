# Real-Time Multilingual Speech-to-Text

FastAPI + WebSocket backend streaming mic audio (16 kHz, 16-bit mono PCM) to the **Gemini Live API**,
with live Hindi/English/Hinglish transcription, a Web Speech API fallback, and a CRUD dashboard
backed by SQLAlchemy (PostgreSQL in production, SQLite locally).

## Structure
```
speech-to-text/
├── backend/
│   ├── __init__.py
│   ├── main.py        # REST CRUD + /ws/transcribe WebSocket + static serving
│   ├── live.py        # Gemini Live config, language heuristic
│   └── db.py          # SQLAlchemy engine + Transcription model
├── frontend/
│   ├── index.html
│   ├── style.css
│   ├── app.js         # recorder, fallback, dashboard
│   └── pcm-worklet.js # AudioWorklet: downsample to 16 kHz Int16 PCM
├── requirements.txt
├── .env.example
├── Dockerfile
├── Procfile
└── README.md
```

## Local setup
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # add GEMINI_API_KEY
uvicorn backend.main:app --reload
```
Open http://localhost:8000 (microphone access works on `localhost` and HTTPS only).
With no `DATABASE_URL` set, a local `transcriptions.db` SQLite file is used.

## API
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/transcriptions?q=` | list / search |
| GET | `/api/transcriptions/{id}` | read one |
| POST | `/api/transcriptions` | create |
| PUT | `/api/transcriptions/{id}` | update title/content |
| DELETE | `/api/transcriptions/{id}` | delete |
| WS | `/ws/transcribe` | stream PCM in, transcript JSON out |

## Deploy (Render / Railway)
1. Push to GitHub. Create a **PostgreSQL** instance on the platform.
2. Create a **Web Service** from the repo (Docker is auto-detected; the `Procfile` also works).
3. Set env vars: `GEMINI_API_KEY`, `DATABASE_URL` (the Postgres connection string), optionally `GEMINI_MODEL`.
4. Deploy. The platform's HTTPS makes the microphone and `wss://` work automatically.

## Notes
- `GEMINI_MODEL` must be a Live-capable model that supports **TEXT** response modality plus input
  transcription. Native-audio models only answer in AUDIO, so use a half-cascade Live model for this setup.
- The Live API returns transcript text but not a language label, so `language_detected` is derived from
  script (Devanagari → Hindi, Latin → English, both → Hinglish). Romanized-only Hindi is reported as English.
- If the Gemini quota is hit, the UI shows the error; switch the engine to **Browser Web Speech** (Chrome/Edge).
