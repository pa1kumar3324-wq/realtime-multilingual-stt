"""Gemini Live API helpers.

``google.genai`` is imported lazily so plain HTTP requests (CRUD, health,
static files) don't pay its import cost on every serverless cold start.
"""
import os
import re

MODEL = (os.getenv("GEMINI_MODEL") or "gemini-live-2.5-flash-preview").strip()

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_LATIN = re.compile(r"[A-Za-z]")


def build_config():
    """TEXT responses + input transcription with automatic language detection."""
    from google.genai import types

    try:
        transcription = types.AudioTranscriptionConfig(language_codes=[])
    except Exception:  # older SDKs without language_codes
        transcription = types.AudioTranscriptionConfig()
    return types.LiveConnectConfig(
        response_modalities=["TEXT"],
        input_audio_transcription=transcription,
        system_instruction="You are a silent transcriber. Never reply to the speaker.",
    )


def detect_language(text: str) -> str:
    """Script-based heuristic: Devanagari -> Hindi, Latin -> English, both -> Hinglish."""
    hi = len(_DEVANAGARI.findall(text))
    en = len(_LATIN.findall(text))
    if hi and en:
        return "Hindi + English (Hinglish)"
    if hi:
        return "Hindi"
    if en:
        return "English"
    return "Unknown"
