from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Set, Tuple


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "да"}


def _parse_int_set(raw: str | None) -> Set[int]:
    out: Set[int] = set()
    if not raw:
        return out
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            continue
    return out


def _parse_allowed_chats(raw: str | None) -> Set[Tuple[int, int | None]]:
    """Parses comma-separated chat bindings: '-100123' or '-100123:42' (chat_id:thread_id)."""
    out: Set[Tuple[int, int | None]] = set()
    if not raw:
        return out
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            c_str, t_str = item.split(":", 1)
            try:
                out.add((int(c_str.strip()), int(t_str.strip())))
            except ValueError:
                continue
        else:
            try:
                out.add((int(item), None))
            except ValueError:
                continue
    return out


@dataclass
class Config:
    bot_token: str
    github_token: str = ""
    github_data_repo: str = "limedemon/tg-bug-vault"
    github_data_branch: str = "main"
    admin_user_ids: Set[int] = field(default_factory=set)
    allowed_chats: Set[Tuple[int, int | None]] = field(default_factory=set)
    capture_mode: str = "all"  # "all" | "media_or_tag"
    react_on_capture: bool = True
    reply_on_capture: bool = False
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    max_media_mb: int = 20
    album_debounce_sec: float = 1.5
    outbox_poll_sec: int = 25
    data_dir: Path = field(default_factory=lambda: Path("data"))

    @classmethod
    def from_env(cls, require_bot_token: bool = True) -> "Config":
        bot_token = (os.getenv("BOT_TOKEN") or "").strip()
        if require_bot_token and not bot_token:
            raise ValueError("BOT_TOKEN is not set in environment variables!")

        capture_mode = (os.getenv("CAPTURE_MODE") or "all").strip().lower()
        if capture_mode not in {"all", "media_or_tag"}:
            capture_mode = "all"

        def _int_env(name: str, default: int, lo: int, hi: int) -> int:
            raw = os.getenv(name)
            if not raw:
                return default
            try:
                return max(lo, min(hi, int(raw.strip())))
            except ValueError:
                return default

        def _float_env(name: str, default: float, lo: float, hi: float) -> float:
            raw = os.getenv(name)
            if not raw:
                return default
            try:
                return max(lo, min(hi, float(raw.strip())))
            except ValueError:
                return default

        return cls(
            bot_token=bot_token,
            github_token=(os.getenv("GITHUB_TOKEN") or "").strip(),
            github_data_repo=(os.getenv("GITHUB_DATA_REPO") or "limedemon/tg-bug-vault").strip(),
            github_data_branch=(os.getenv("GITHUB_DATA_BRANCH") or "main").strip() or "main",
            admin_user_ids=_parse_int_set(os.getenv("ADMIN_USER_IDS")),
            allowed_chats=_parse_allowed_chats(os.getenv("ALLOWED_CHAT_IDS")),
            capture_mode=capture_mode,
            react_on_capture=_parse_bool(os.getenv("REACT_ON_CAPTURE"), True),
            reply_on_capture=_parse_bool(os.getenv("REPLY_ON_CAPTURE"), False),
            gemini_api_key=(os.getenv("GEMINI_API_KEY") or "").strip(),
            gemini_model=(os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip(),
            max_media_mb=_int_env("MAX_MEDIA_MB", 20, 1, 20),
            album_debounce_sec=_float_env("ALBUM_DEBOUNCE_SEC", 1.5, 0.3, 10.0),
            outbox_poll_sec=_int_env("OUTBOX_POLL_SEC", 25, 10, 300),
            data_dir=Path((os.getenv("DATA_DIR") or "data").strip()),
        )
