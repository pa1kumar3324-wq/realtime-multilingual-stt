"""Gemini Live API helpers."""
import os
import re

from google.genai import types

MODEL = os.getenv("GEMINI_MODEL", "gemini-live-2.5-flash-preview")

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_LATIN = re.compile(r"[A-Za-z]")


def build_config() -> types.LiveConnectConfig:
    """TEXT responses + input transcription with automatic language detection."""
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
