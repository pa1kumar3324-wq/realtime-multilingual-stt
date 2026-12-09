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
├── app.py             # Vercel entrypoint (re-exports backend.main:app)
├── vercel.json
├── .python-version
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

## Deploy to Vercel (HTTP + dashboard) — read the WebSocket note
1. Push to GitHub, import the repo in Vercel (framework preset: *Other/FastAPI*; no `pyproject.toml` needed).
2. Environment variables: `DATABASE_URL` (Supabase **Session pooler**, port 5432), `GEMINI_API_KEY`,
   optional `GEMINI_MODEL`, `WS_PUBLIC_URL`.
3. Check `https://<app>.vercel.app/api/health?db=1` — it reports missing env vars and DB connectivity as JSON.

**WebSockets:** Vercel serverless functions cannot accept WebSocket connections, so `/ws/transcribe` cannot run there.
Deploy this same repo (Dockerfile) to Render/Railway/Fly, then set on Vercel
`WS_PUBLIC_URL=wss://<that-host>/ws/transcribe`, and on that host `WS_ALLOWED_ORIGINS=https://<app>.vercel.app`.
Without `WS_PUBLIC_URL` the UI automatically falls back to the Browser Web Speech engine.

## Deploy (Render / Railway — full app incl. WebSocket)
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
