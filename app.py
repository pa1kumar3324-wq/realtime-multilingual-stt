"""Vercel entrypoint.

Vercel's Python runtime looks for a top-level ``app`` ASGI object in one of
app.py / index.py / server.py / main.py (no pyproject.toml needed). The real
application lives in backend/main.py and is re-exported here.
"""
import sys
from pathlib import Path

# Make `import backend...` work no matter what the runtime's cwd is.
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, _ROOT.as_posix())

from fastapi import FastAPI  # noqa: E402,F401  (explicit FastAPI import helps Vercel's entrypoint detection)

from backend.main import app  # noqa: E402

__all__ = ["app"]
