from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger("transcriber")

TRANSCRIBABLE_KINDS = {"voice", "audio", "video_note"}
MAX_INLINE_BYTES = 14 * 1024 * 1024  # keep inline base64 payload comfortably under Gemini REST limit


class MediaTranscriber:
    """Optional Gemini REST transcriber for voice messages, audio files, and кружочки (video_note).
    If GEMINI_API_KEY is empty, returns None cleanly (Antigravity still reads raw .ogg/.mp4 directly!)."""

    def __init__(self, api_key: str, model: str = "gemini-2.5-flash"):
        self.api_key = api_key.strip()
        self.model = model.strip() or "gemini-2.5-flash"

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def transcribe(self, file_path: Path, kind: str, mime_type: str) -> Optional[str]:
        if not self.enabled or kind not in TRANSCRIBABLE_KINDS:
            return None
        if not file_path.exists():
            return None
        size = file_path.stat().st_size
        if size <= 0 or size > MAX_INLINE_BYTES:
            return None

        clean_mime = (mime_type or ("video/mp4" if kind == "video_note" else "audio/ogg")).split(";")[0].strip()
        raw_b64 = base64.b64encode(file_path.read_bytes()).decode("ascii")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        prompt = (
            "Расшифруй дословно речь из этого голосового сообщения / видеокружочка тестировщика игры. "
            "Сохраняй игровые термины, названия багов и числа. Верни только чистый текст расшифровки без вводных фраз."
        )
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": clean_mime, "data": raw_b64}},
                    ]
                }
            ]
        }
        try:
            resp = requests.post(url, params={"key": self.api_key}, json=payload, timeout=45.0)
            if not resp.ok:
                logger.warning("Gemini transcription HTTP %s: %s", resp.status_code, resp.text[:180])
                return None
            data = resp.json()
            cands = data.get("candidates") or []
            if not cands:
                return None
            parts = ((cands[0].get("content") or {}).get("parts")) or []
            txt = "".join(str(p.get("text") or "") for p in parts).strip()
            return txt or None
        except Exception as exc:
            logger.warning("Gemini transcription error: %s", exc)
            return None
