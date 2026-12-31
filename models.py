from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

VALID_STATUSES = ("open", "in_progress", "fixed", "wontfix")

MEDIA_BADGES = {
    "photo": "🖼 Фото",
    "video": "🎬 Видео",
    "video_note": "⭕ Кружочек",
    "voice": "🎙 Голосовое",
    "audio": "🎵 Аудио",
    "animation": "🎞 GIF",
    "document": "📎 Файл",
    "sticker": "🙂 Стикер",
}

STATUS_BADGES = {
    "open": "🔴 OPEN",
    "in_progress": "🟡 IN PROGRESS",
    "fixed": "✅ FIXED",
    "wontfix": "⚪ WONTFIX",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass
class MediaItem:
    kind: str  # photo | video | video_note | voice | audio | animation | document | sticker
    file_id: str
    file_unique_id: str = ""
    file_name: str = ""
    mime_type: str = ""
    file_size: int = 0
    duration: int = 0
    width: int = 0
    height: int = 0
    vault_rel_path: str = ""  # e.g. bugs/2026-12-31/bug_0001/media/01_video_note.mp4
    downloaded: bool = False
    skip_reason: str = ""
    transcript: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MediaItem":
        return cls(
            kind=str(data.get("kind") or "document"),
            file_id=str(data.get("file_id") or ""),
            file_unique_id=str(data.get("file_unique_id") or ""),
            file_name=str(data.get("file_name") or ""),
            mime_type=str(data.get("mime_type") or ""),
            file_size=int(data.get("file_size") or 0),
            duration=int(data.get("duration") or 0),
            width=int(data.get("width") or 0),
            height=int(data.get("height") or 0),
            vault_rel_path=str(data.get("vault_rel_path") or ""),
            downloaded=bool(data.get("downloaded", False)),
            skip_reason=str(data.get("skip_reason") or ""),
            transcript=str(data.get("transcript") or ""),
        )


@dataclass
class BugRecord:
    bug_id: int
    created_at_iso: str
    chat_id: int
    chat_title: str
    thread_id: Optional[int] = None
    message_ids: List[int] = field(default_factory=list)
    author_id: int = 0
    author_name: str = "Unknown"
    author_username: str = ""
    text: str = ""
    reply_to_message_id: Optional[int] = None
    reply_to_author: str = ""
    reply_to_excerpt: str = ""
    reply_to_bug_id: Optional[int] = None
    forwarded_from: str = ""
    media: List[MediaItem] = field(default_factory=list)
    status: str = "open"
    resolution_note: str = ""
    updated_at_iso: str = ""
    edited: bool = False
    report_rel_path: str = ""

    @property
    def date_folder(self) -> str:
        return (self.created_at_iso or utc_now_iso())[:10]

    @property
    def folder_rel_path(self) -> str:
        return f"bugs/{self.date_folder}/bug_{self.bug_id:04d}"

    def ensure_report_path(self) -> str:
        if not self.report_rel_path:
            self.report_rel_path = f"{self.folder_rel_path}/report.md"
        return self.report_rel_path

    def to_dict(self) -> Dict[str, Any]:
        self.ensure_report_path()
        d = asdict(self)
        d["media"] = [m.to_dict() for m in self.media]
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BugRecord":
        media = [MediaItem.from_dict(m) for m in (data.get("media") or []) if isinstance(m, dict)]
        rec = cls(
            bug_id=int(data["bug_id"]),
            created_at_iso=str(data.get("created_at_iso") or utc_now_iso()),
            chat_id=int(data.get("chat_id") or 0),
            chat_title=str(data.get("chat_title") or ""),
            thread_id=data.get("thread_id"),
            message_ids=[int(x) for x in (data.get("message_ids") or [])],
            author_id=int(data.get("author_id") or 0),
            author_name=str(data.get("author_name") or "Unknown"),
            author_username=str(data.get("author_username") or ""),
            text=str(data.get("text") or ""),
            reply_to_message_id=data.get("reply_to_message_id"),
            reply_to_author=str(data.get("reply_to_author") or ""),
            reply_to_excerpt=str(data.get("reply_to_excerpt") or ""),
            reply_to_bug_id=data.get("reply_to_bug_id"),
            forwarded_from=str(data.get("forwarded_from") or ""),
            media=media,
            status=str(data.get("status") or "open"),
            resolution_note=str(data.get("resolution_note") or ""),
            updated_at_iso=str(data.get("updated_at_iso") or ""),
            edited=bool(data.get("edited", False)),
            report_rel_path=str(data.get("report_rel_path") or ""),
        )
        rec.ensure_report_path()
        return rec


@dataclass
class ChatBinding:
    chat_id: int
    title: str
    chat_type: str = "group"
    thread_id: Optional[int] = None
    enabled: bool = True
    added_at_iso: str = field(default_factory=utc_now_iso)

    @property
    def key(self) -> str:
        return f"{self.chat_id}:{self.thread_id}" if self.thread_id is not None else str(self.chat_id)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ChatBinding":
        return cls(
            chat_id=int(data["chat_id"]),
            title=str(data.get("title") or str(data["chat_id"])),
            chat_type=str(data.get("chat_type") or "group"),
            thread_id=data.get("thread_id"),
            enabled=bool(data.get("enabled", True)),
            added_at_iso=str(data.get("added_at_iso") or utc_now_iso()),
        )


def _format_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "—"
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _escape_table(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def media_summary_icons(bug: BugRecord) -> str:
    if not bug.media:
        return "💬 Текст"
    seen: List[str] = []
    for m in bug.media:
        badge = MEDIA_BADGES.get(m.kind, "📎 Файл")
        if badge not in seen:
            seen.append(badge)
    if bug.text.strip():
        return " + ".join(seen)
    return " + ".join(seen)


def render_report_md(bug: BugRecord) -> str:
    status_label = STATUS_BADGES.get(bug.status, bug.status.upper())
    author_disp = bug.author_name
    if bug.author_username:
        author_disp += f" (@{bug.author_username})"

    lines: List[str] = [
        f"# Bug #{bug.bug_id:04d} — {status_label}",
        "",
        "| Поле | Значение |",
        "| --- | --- |",
        f"| **ID** | `#{bug.bug_id:04d}` |",
        f"| **Статус** | {status_label} |",
        f"| **Дата (UTC)** | `{bug.created_at_iso}` |",
        f"| **Автор** | {_escape_table(author_disp)} (`{bug.author_id}`) |",
        f"| **Чат** | {_escape_table(bug.chat_title)} (`{bug.chat_id}`) |",
    ]
    if bug.thread_id is not None:
        lines.append(f"| **Топик (Thread)** | `{bug.thread_id}` |")
    if bug.message_ids:
        lines.append(f"| **Message IDs** | `{', '.join(str(i) for i in bug.message_ids)}` |")
    if bug.forwarded_from:
        lines.append(f"| **Переслано от** | {_escape_table(bug.forwarded_from)} |")
    if bug.edited:
        lines.append(f"| **Отредактировано** | Да (`{bug.updated_at_iso}`) |")
    if bug.resolution_note:
        lines.append(f"| **Комментарий / Фикс** | {_escape_table(bug.resolution_note)} |")

    if bug.reply_to_message_id is not None:
        lines.extend(["", "## ↩ Ответ на сообщение"])
        if bug.reply_to_bug_id is not None:
            lines.append(f"- Связано с **Bug `#{bug.reply_to_bug_id:04d}`** (msg `{bug.reply_to_message_id}`)")
        else:
            lines.append(f"- Message ID: `{bug.reply_to_message_id}`")
        if bug.reply_to_author:
            lines.append(f"- Автор: **{bug.reply_to_author}**")
        if bug.reply_to_excerpt:
            lines.append(f"> {bug.reply_to_excerpt}")

    lines.extend(["", "## 💬 Текст / Подпись"])
    if bug.text.strip():
        lines.append(bug.text.strip())
    else:
        lines.append("*(без текста — смотри медиа ниже)*")

    if bug.media:
        lines.extend(["", "## 📦 Медиафайлы"])
        for idx, m in enumerate(bug.media, start=1):
            badge = MEDIA_BADGES.get(m.kind, m.kind)
            meta_parts = [_format_size(m.file_size)]
            if m.duration > 0:
                meta_parts.append(f"{m.duration}s")
            if m.width > 0 and m.height > 0:
                meta_parts.append(f"{m.width}x{m.height}")
            if m.mime_type:
                meta_parts.append(m.mime_type)
            meta_str = ", ".join(meta_parts)

            if m.downloaded and m.vault_rel_path:
                # Relative link from bugs/YYYY-MM-DD/bug_XXXX/report.md -> media/...
                rel_from_report = m.vault_rel_path.replace(f"{bug.folder_rel_path}/", "")
                lines.append(f"{idx}. **{badge}** — [`{m.file_name or rel_from_report}`]({rel_from_report}) ({meta_str})")
                lines.append(f"   - Путь в vault: `{m.vault_rel_path}`")
            else:
                reason = m.skip_reason or "не скачано"
                lines.append(f"{idx}. **{badge}** — ⚠️ *{reason}* (`{m.file_name or m.kind}`, {meta_str}, `file_id={m.file_id}`)")

            if m.transcript.strip():
                lines.append("   - **Расшифровка речи:**")
                for tline in m.transcript.strip().splitlines():
                    lines.append(f"     > {tline}")

    lines.append("")
    return "\n".join(lines)


def render_index_md(bugs: List[BugRecord], chats: List[ChatBinding]) -> str:
    sorted_bugs = sorted(bugs, key=lambda b: b.bug_id, reverse=True)
    open_bugs = [b for b in sorted_bugs if b.status in ("open", "in_progress")]
    closed_bugs = [b for b in sorted_bugs if b.status not in ("open", "in_progress")]

    lines: List[str] = [
        "# 🐛 Telegram Bug Vault — Индекс репортов тестеров",
        "",
        f"- **Обновлено (UTC):** `{utc_now_iso()}`",
        f"- **Всего записей:** `{len(sorted_bugs)}` (Открыто: `{len(open_bugs)}`, Закрыто: `{len(closed_bugs)}`)",
        f"- **Подключённых чатов:** `{len([c for c in chats if c.enabled])}`",
        "",
    ]

    def _append_table(title: str, items: List[BugRecord]) -> None:
        lines.append(f"## {title} ({len(items)})")
        lines.append("")
        if not items:
            lines.append("*(пока пусто)*")
            lines.append("")
            return
        lines.append("| ID | Статус | Дата | Автор | Тип | Кратко | Отчёт |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for b in items:
            b.ensure_report_path()
            snippet = b.text.strip()
            if not snippet:
                transcripts = [m.transcript.strip() for m in b.media if m.transcript.strip()]
                snippet = f"[Речь] {transcripts[0]}" if transcripts else f"({len(b.media)} медиа)"
            snippet = _escape_table(snippet)
            if len(snippet) > 90:
                snippet = snippet[:87] + "..."
            date_short = b.created_at_iso.replace("T", " ").replace("Z", "")[:16]
            author = _escape_table(b.author_name)
            st = STATUS_BADGES.get(b.status, b.status)
            rel_link = b.report_rel_path.replace("bugs/", "", 1)
            lines.append(
                f"| `#{b.bug_id:04d}` | {st} | `{date_short}` | {author} | {media_summary_icons(b)} | {snippet} | [report]({rel_link}) |"
            )
        lines.append("")

    _append_table("🔴 Актуальные баги", open_bugs)
    _append_table("✅ Исправленные / закрытые", closed_bugs)
    return "\n".join(lines)
