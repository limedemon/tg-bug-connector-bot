from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger("tg_api")


class TelegramAPI:
    """Lightweight pure-Python Telegram Bot API client (zero native dependencies for Bothost)."""

    def __init__(self, token: str):
        self._token = token
        self._base = f"https://api.telegram.org/bot{token}"
        self._file_base = f"https://api.telegram.org/file/bot{token}"
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "IssekaiBugConnectorBot/1.0"})

    def _call(self, method: str, payload: Dict[str, Any] | None = None, timeout: float = 35.0) -> Dict[str, Any]:
        url = f"{self._base}/{method}"
        resp = self._session.post(url, json=payload or {}, timeout=timeout)
        if resp.status_code == 429:
            try:
                retry_after = float((resp.json().get("parameters") or {}).get("retry_after") or 2.0)
            except Exception:
                retry_after = 2.0
            time.sleep(min(retry_after + 0.5, 15.0))
            resp = self._session.post(url, json=payload or {}, timeout=timeout)
        data = resp.json()
        if not data.get("ok"):
            desc = data.get("description") or f"HTTP {resp.status_code}"
            raise RuntimeError(f"Telegram {method} failed: {desc}")
        return data.get("result")

    def get_me(self) -> Dict[str, Any]:
        return self._call("getMe", timeout=15.0)

    def get_updates(
        self,
        offset: int = 0,
        timeout: int = 25,
        allowed_updates: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "offset": offset,
            "timeout": timeout,
            "limit": 100,
        }
        if allowed_updates:
            payload["allowed_updates"] = allowed_updates
        res = self._call("getUpdates", payload, timeout=timeout + 15.0)
        return res if isinstance(res, list) else []

    def send_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str = "HTML",
        reply_to_message_id: Optional[int] = None,
        message_thread_id: Optional[int] = None,
        disable_notification: bool = True,
    ) -> Optional[Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4096],
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
            "disable_notification": disable_notification,
        }
        if reply_to_message_id is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": True,
            }
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        try:
            return self._call("sendMessage", payload, timeout=20.0)
        except Exception as exc:
            logger.warning("sendMessage failed for chat %s: %s", chat_id, exc)
            return None

    def set_message_reaction(self, chat_id: int, message_id: int, emoji: str = "👀") -> bool:
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "reaction": [{"type": "emoji", "emoji": emoji}],
            "is_big": False,
        }
        try:
            self._call("setMessageReaction", payload, timeout=10.0)
            return True
        except Exception:
            return False

    def get_file(self, file_id: str) -> Dict[str, Any]:
        return self._call("getFile", {"file_id": file_id}, timeout=20.0)

    def download_file(self, remote_file_path: str, dest_path: Path, max_bytes: int) -> int:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        url = f"{self._file_base}/{remote_file_path.lstrip('/')}"
        written = 0
        with self._session.get(url, stream=True, timeout=60.0) as resp:
            resp.raise_for_status()
            tmp = dest_path.with_suffix(dest_path.suffix + ".part")
            with tmp.open("wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        f.close()
                        tmp.unlink(missing_ok=True)
                        raise ValueError(f"File exceeds max allowed size ({max_bytes // (1024 * 1024)} MB)")
                    f.write(chunk)
            tmp.replace(dest_path)
        return written

    def send_document(
        self,
        chat_id: int,
        file_path: Path,
        caption: str = "",
        message_thread_id: Optional[int] = None,
    ) -> bool:
        url = f"{self._base}/sendDocument"
        data: Dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:1024]
        if message_thread_id is not None:
            data["message_thread_id"] = str(message_thread_id)
        try:
            with file_path.open("rb") as f:
                resp = self._session.post(url, data=data, files={"document": (file_path.name, f)}, timeout=60.0)
            return resp.ok and resp.json().get("ok") is True
        except Exception as exc:
            logger.warning("sendDocument failed: %s", exc)
            return False

    def is_chat_admin(self, chat_id: int, user_id: int) -> bool:
        try:
            admins = self._call("getChatAdministrators", {"chat_id": chat_id}, timeout=15.0)
            for m in admins or []:
                u = m.get("user") or {}
                if int(u.get("id") or 0) == user_id:
                    return True
        except Exception:
            pass
        return False

    def set_my_commands(self, commands: List[Dict[str, str]]) -> None:
        try:
            self._call("setMyCommands", {"commands": commands}, timeout=15.0)
        except Exception as exc:
            logger.warning("setMyCommands failed: %s", exc)
