from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from models import BugRecord, ChatBinding, VALID_STATUSES, render_index_md, render_report_md, utc_now_iso


class BugStorage:
    """Thread-safe local JSON + Markdown persistence for captured bugs and bound chats."""

    def __init__(self, data_dir: Path, initial_allowed: set[Tuple[int, Optional[int]]] | None = None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.chats_path = self.data_dir / "chats.json"
        self.offset_path = self.data_dir / "offset.json"
        self.settings_path = self.data_dir / "settings.json"
        self._lock = threading.RLock()

        self.next_bug_id: int = 1
        self.bugs: Dict[int, BugRecord] = {}
        self.msg_index: Dict[str, int] = {}  # "{chat_id}:{message_id}" -> bug_id
        self.chats: Dict[str, ChatBinding] = {}
        self.settings: Dict[str, Any] = {}

        self._load()
        if initial_allowed:
            for chat_id, thread_id in initial_allowed:
                self.bind_chat(chat_id, title=f"Chat {chat_id}", chat_type="group", thread_id=thread_id)

    def _atomic_write_json(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    def _load(self) -> None:
        with self._lock:
            if self.state_path.exists():
                try:
                    raw = json.loads(self.state_path.read_text(encoding="utf-8-sig"))
                    self._apply_state_dict(raw)
                except Exception:
                    pass
            if self.chats_path.exists():
                try:
                    raw_c = json.loads(self.chats_path.read_text(encoding="utf-8"))
                    for item in raw_c.get("chats") or []:
                        b = ChatBinding.from_dict(item)
                        self.chats[b.key] = b
                except Exception:
                    pass
            if self.settings_path.exists():
                try:
                    self.settings = json.loads(self.settings_path.read_text(encoding="utf-8"))
                except Exception:
                    self.settings = {}

    def _apply_state_dict(self, raw: Dict[str, Any]) -> None:
        max_seen = 0
        for item in raw.get("bugs") or []:
            try:
                rec = BugRecord.from_dict(item)
                self.bugs[rec.bug_id] = rec
                if rec.bug_id > max_seen:
                    max_seen = rec.bug_id
                for mid in rec.message_ids:
                    self.msg_index[f"{rec.chat_id}:{mid}"] = rec.bug_id
            except Exception:
                continue
        raw_next = int(raw.get("next_bug_id") or 1)
        self.next_bug_id = max(self.next_bug_id, raw_next, max_seen + 1)

    def export_state_dict(self) -> Dict[str, Any]:
        with self._lock:
            ordered = [self.bugs[k].to_dict() for k in sorted(self.bugs.keys())]
            return {
                "schema_version": 1,
                "updated_at_iso": utc_now_iso(),
                "next_bug_id": self.next_bug_id,
                "bugs": ordered,
            }

    def save_state(self) -> None:
        with self._lock:
            self._atomic_write_json(self.state_path, self.export_state_dict())
            index_path = self.data_dir / "bugs" / "INDEX.md"
            index_path.parent.mkdir(parents=True, exist_ok=True)
            index_path.write_text(render_index_md(list(self.bugs.values()), list(self.chats.values())), encoding="utf-8")

    def save_chats(self) -> None:
        with self._lock:
            payload = {"chats": [c.to_dict() for c in self.chats.values()]}
            self._atomic_write_json(self.chats_path, payload)

    def save_settings(self) -> None:
        with self._lock:
            self._atomic_write_json(self.settings_path, self.settings)

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self.settings.get(key, default)

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self.settings[key] = value
            self.save_settings()

    def load_offset(self) -> int:
        if not self.offset_path.exists():
            return 0
        try:
            raw = json.loads(self.offset_path.read_text(encoding="utf-8"))
            return int(raw.get("offset") or 0)
        except Exception:
            return 0

    def save_offset(self, offset: int) -> None:
        self._atomic_write_json(self.offset_path, {"offset": int(offset)})

    def merge_remote_state(self, remote_state: Dict[str, Any]) -> int:
        """Merges state.json fetched from GitHub Vault on startup so restarts never reset IDs or statuses."""
        merged = 0
        with self._lock:
            max_id = self.next_bug_id - 1
            for item in remote_state.get("bugs") or []:
                try:
                    rem = BugRecord.from_dict(item)
                except Exception:
                    continue
                if rem.bug_id > max_id:
                    max_id = rem.bug_id
                local = self.bugs.get(rem.bug_id)
                if local is None:
                    self.bugs[rem.bug_id] = rem
                    for mid in rem.message_ids:
                        self.msg_index[f"{rem.chat_id}:{mid}"] = rem.bug_id
                    merged += 1
                else:
                    # Remote status changes (e.g. from Antigravity connector.py mark) win if newer!
                    if (rem.updated_at_iso or "") >= (local.updated_at_iso or ""):
                        local.status = rem.status
                        local.resolution_note = rem.resolution_note
                        local.updated_at_iso = rem.updated_at_iso
            rem_next = int(remote_state.get("next_bug_id") or 1)
            self.next_bug_id = max(self.next_bug_id, rem_next, max_id + 1)
            self.save_state()
        return merged

    def bind_chat(self, chat_id: int, title: str, chat_type: str = "group", thread_id: Optional[int] = None) -> ChatBinding:
        with self._lock:
            binding = ChatBinding(
                chat_id=chat_id,
                title=title or str(chat_id),
                chat_type=chat_type,
                thread_id=thread_id,
                enabled=True,
            )
            self.chats[binding.key] = binding
            self.save_chats()
            return binding

    def unbind_chat(self, chat_id: int, thread_id: Optional[int] = None) -> bool:
        with self._lock:
            key = f"{chat_id}:{thread_id}" if thread_id is not None else str(chat_id)
            if key in self.chats:
                self.chats[key].enabled = False
                self.save_chats()
                return True
            if thread_id is not None and str(chat_id) in self.chats:
                self.chats[str(chat_id)].enabled = False
                self.save_chats()
                return True
            return False

    def is_chat_enabled(self, chat_id: int, thread_id: Optional[int], strict_allowed: set[Tuple[int, Optional[int]]]) -> bool:
        with self._lock:
            if strict_allowed:
                return (chat_id, thread_id) in strict_allowed or (chat_id, None) in strict_allowed
            if thread_id is not None:
                t_key = f"{chat_id}:{thread_id}"
                if t_key in self.chats:
                    return self.chats[t_key].enabled
            c_key = str(chat_id)
            if c_key in self.chats:
                return self.chats[c_key].enabled
            return False

    def has_chat_entry(self, chat_id: int, thread_id: Optional[int] = None) -> bool:
        with self._lock:
            if thread_id is not None and f"{chat_id}:{thread_id}" in self.chats:
                return True
            return str(chat_id) in self.chats

    def list_chats(self) -> List[ChatBinding]:
        with self._lock:
            return list(self.chats.values())

    def find_bug_by_message(self, chat_id: int, message_id: int) -> Optional[BugRecord]:
        with self._lock:
            bid = self.msg_index.get(f"{chat_id}:{message_id}")
            if bid is None:
                return None
            return self.bugs.get(bid)

    def allocate_bug_id(self) -> int:
        with self._lock:
            bid = self.next_bug_id
            self.next_bug_id += 1
            return bid

    def save_bug(self, bug: BugRecord) -> Path:
        with self._lock:
            bug.ensure_report_path()
            self.bugs[bug.bug_id] = bug
            for mid in bug.message_ids:
                self.msg_index[f"{bug.chat_id}:{mid}"] = bug.bug_id
            report_path = self.data_dir / bug.report_rel_path
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(render_report_md(bug), encoding="utf-8")
            self.save_state()
            return report_path

    def update_bug_status(self, bug_id: int, status: str, note: str = "") -> Optional[BugRecord]:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status}")
        with self._lock:
            bug = self.bugs.get(bug_id)
            if not bug:
                return None
            bug.status = status
            if note:
                bug.resolution_note = note
            bug.updated_at_iso = utc_now_iso()
            self.save_bug(bug)
            return bug

    def update_bug_text(self, chat_id: int, message_id: int, new_text: str) -> Optional[BugRecord]:
        with self._lock:
            bug = self.find_bug_by_message(chat_id, message_id)
            if not bug:
                return None
            bug.text = new_text
            bug.edited = True
            bug.updated_at_iso = utc_now_iso()
            self.save_bug(bug)
            return bug

    def get_bug(self, bug_id: int) -> Optional[BugRecord]:
        with self._lock:
            return self.bugs.get(bug_id)

    def list_bugs(self, status: str | None = None, limit: int = 20) -> List[BugRecord]:
        with self._lock:
            items = sorted(self.bugs.values(), key=lambda b: b.bug_id, reverse=True)
            if status and status != "all":
                if status == "active":
                    items = [b for b in items if b.status in ("open", "in_progress")]
                else:
                    items = [b for b in items if b.status == status]
            return items[:limit]

    def stats(self) -> Dict[str, int]:
        with self._lock:
            total = len(self.bugs)
            open_cnt = sum(1 for b in self.bugs.values() if b.status == "open")
            prog_cnt = sum(1 for b in self.bugs.values() if b.status == "in_progress")
            fixed_cnt = sum(1 for b in self.bugs.values() if b.status == "fixed")
            media_cnt = sum(len(b.media) for b in self.bugs.values())
            return {
                "total": total,
                "open": open_cnt,
                "in_progress": prog_cnt,
                "fixed": fixed_cnt,
                "media": media_cnt,
            }
