from __future__ import annotations

import html
import logging
import re
import signal
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import Config
from github_sync import GitHubSyncWorker, GitHubVaultClient
from models import BugRecord, MediaItem, STATUS_BADGES, VALID_STATUSES, media_summary_icons, utc_now_iso
from storage import BugStorage
from telegram_api import TelegramAPI
from telegram_media import (
    extract_author,
    extract_forward_origin,
    extract_media_items,
    extract_message_iso,
    extract_message_text,
    extract_reply_info,
    resolve_extension,
)
from transcriber import MediaTranscriber

logger = logging.getLogger("bug_bot")

BUG_TAG_RE = re.compile(r"(?i)(?:^|\s)(?:#?баг|#?bug|#?фикс|#?fix|#?ошибка|#?краш)(?:\b|$)")
STATUS_REACTION_MAP = {
    "open": "👀",
    "in_progress": "🛠",
    "fixed": "👍",
}


@dataclass
class PendingAlbum:
    key: str
    chat_id: int
    thread_id: Optional[int]
    messages: List[Dict[str, Any]] = field(default_factory=list)
    last_seen: float = field(default_factory=time.monotonic)


class BugConnectorBot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tg = TelegramAPI(cfg.bot_token)
        self.storage = BugStorage(cfg.data_dir, initial_allowed=cfg.allowed_chats)
        self.transcriber = MediaTranscriber(cfg.gemini_api_key, cfg.gemini_model)
        self.gh_client = GitHubVaultClient(cfg.github_token, cfg.github_data_repo, cfg.github_data_branch)
        self.gh_worker = GitHubSyncWorker(
            client=self.gh_client,
            storage=self.storage,
            outbox_poll_sec=cfg.outbox_poll_sec,
            on_outbox_event=self._handle_outbox_event,
        )

        self._stop = threading.Event()
        self._albums_lock = threading.Lock()
        self._albums: Dict[str, PendingAlbum] = {}
        self._bot_id: int = 0
        self._bot_username: str = ""
        self._capture_mode: str = str(self.storage.get_setting("capture_mode", cfg.capture_mode))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def _bootstrap_from_github(self) -> None:
        ok, msg = self.gh_client.verify_connection()
        logger.info("GitHub Vault: %s", msg)
        if not ok:
            return
        remote = self.gh_client.fetch_remote_state()
        if remote:
            merged = self.storage.merge_remote_state(remote)
            logger.info(
                "Synced state from %s (merged=%d, total_bugs=%d, next_id=%d)",
                self.cfg.github_data_repo,
                merged,
                len(self.storage.bugs),
                self.storage.next_bug_id,
            )

    def _register_commands(self) -> None:
        self.tg.set_my_commands(
            [
                {"command": "bind", "description": "Подключить этот чат (или топик) к сбору багов"},
                {"command": "unbind", "description": "Отключить сбор багов в этом чате"},
                {"command": "status", "description": "Статус бота, GitHub Vault и статистика"},
                {"command": "bugs", "description": "Список последних багов (open / all / fixed)"},
                {"command": "fix", "description": "Пометить баг исправленным: /fix 12 комментарий"},
                {"command": "mode", "description": "Режим сбора: all или media_or_tag"},
                {"command": "export", "description": "Выгрузить архив багов ZIP (админ)"},
            ]
        )

    def run(self) -> None:
        me = self.tg.get_me()
        self._bot_id = int(me.get("id") or 0)
        self._bot_username = str(me.get("username") or "")
        logger.info("Started @%s (id=%s) | mode=%s | gemini=%s", self._bot_username, self._bot_id, self._capture_mode, self.transcriber.enabled)

        self._bootstrap_from_github()
        self._register_commands()
        self.gh_worker.start()

        offset = self.storage.load_offset()
        allowed_updates = ["message", "edited_message", "channel_post", "edited_channel_post", "my_chat_member"]

        def _sig_handler(_signum: int, _frame: Any) -> None:
            logger.info("Shutdown signal received...")
            self._stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _sig_handler)
            except Exception:
                pass

        try:
            while not self._stop.is_set():
                try:
                    updates = self.tg.get_updates(offset=offset, timeout=20, allowed_updates=allowed_updates)
                except Exception as exc:
                    logger.warning("getUpdates error: %s", exc)
                    time.sleep(3.0)
                    continue

                for upd in updates:
                    uid = int(upd.get("update_id") or 0)
                    if uid >= offset:
                        offset = uid + 1
                    try:
                        self._handle_update(upd)
                    except Exception as exc:
                        logger.exception("Error handling update %s: %s", uid, exc)

                if updates:
                    self.storage.save_offset(offset)

                self._flush_ready_albums(force=False)
        finally:
            self._flush_ready_albums(force=True)
            self.gh_worker.stop()
            logger.info("Bot stopped cleanly.")

    # ------------------------------------------------------------------
    # Permissions & Outbox
    # ------------------------------------------------------------------
    def _is_admin(self, chat_id: int, user_id: int, chat_type: str) -> bool:
        if user_id in self.cfg.admin_user_ids:
            return True
        if not self.cfg.admin_user_ids:
            if chat_type == "private":
                return True
            return self.tg.is_chat_admin(chat_id, user_id)
        if chat_type in ("group", "supergroup"):
            return self.tg.is_chat_admin(chat_id, user_id)
        return False

    def _handle_outbox_event(self, event: Dict[str, Any]) -> None:
        """Delivers AI/developer fix notifications pushed to GitHub Vault outbox/ back to Telegram chat."""
        chat_id = event.get("chat_id")
        text = str(event.get("message") or "").strip()
        if not chat_id or not text:
            return
        reply_mid = event.get("reply_to_message_id")
        thread_id = event.get("thread_id")
        status = str(event.get("status") or "")
        self.tg.send_message(
            chat_id=int(chat_id),
            text=text,
            parse_mode="HTML",
            reply_to_message_id=int(reply_mid) if isinstance(reply_mid, int) else None,
            message_thread_id=int(thread_id) if isinstance(thread_id, int) else None,
            disable_notification=False,
        )
        if isinstance(reply_mid, int) and status in STATUS_REACTION_MAP:
            self.tg.set_message_reaction(int(chat_id), int(reply_mid), STATUS_REACTION_MAP[status])

    # ------------------------------------------------------------------
    # Update Routing
    # ------------------------------------------------------------------
    def _handle_update(self, upd: Dict[str, Any]) -> None:
        if "my_chat_member" in upd:
            self._handle_my_chat_member(upd["my_chat_member"])
            return

        if "edited_message" in upd:
            self._handle_edited_message(upd["edited_message"])
            return

        if "edited_channel_post" in upd:
            self._handle_edited_message(upd["edited_channel_post"])
            return

        msg = upd.get("message") or upd.get("channel_post")
        if isinstance(msg, dict):
            self._handle_message(msg)

    def _handle_my_chat_member(self, ev: Dict[str, Any]) -> None:
        chat = ev.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        title = str(chat.get("title") or chat.get("username") or chat_id)
        chat_type = str(chat.get("type") or "group")
        new_status = str((ev.get("new_chat_member") or {}).get("status") or "")

        if new_status in ("member", "administrator"):
            if not self.cfg.allowed_chats:
                self.storage.bind_chat(chat_id, title=title, chat_type=chat_type, thread_id=None)
                logger.info("Auto-bound chat %s (%s)", title, chat_id)
                self.tg.send_message(
                    chat_id,
                    (
                        "🐛 <b>Bug Connector подключён к этому чату!</b>\n\n"
                        "Теперь я автоматически сохраняю в приватный GitHub Vault все репорты тестеров:\n"
                        "• 💬 сообщения, ответы и пересылки\n"
                        "• 🖼 фото и альбомы\n"
                        "• 🎬 видео и GIF\n"
                        "• ⭕ видеокружочки\n"
                        "• 🎙 голосовые, аудио и файлы\n\n"
                        "<i>Важно: убедитесь, что бот назначен админом чата или у него выключен Privacy Mode в @BotFather, чтобы он видел все сообщения.</i>\n"
                        "Команды: /status, /bugs, /mode, /unbind"
                    ),
                )
        elif new_status in ("left", "kicked"):
            self.storage.unbind_chat(chat_id, thread_id=None)
            logger.info("Unbound chat %s (%s) after removal", title, chat_id)

    def _handle_edited_message(self, msg: Dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        msg_id = int(msg.get("message_id") or 0)
        new_text = extract_message_text(msg)
        updated = self.storage.update_bug_text(chat_id, msg_id, new_text)
        if updated:
            logger.info("Updated edited bug #%04d (msg %s)", updated.bug_id, msg_id)
            self.gh_worker.enqueue_bug(updated.bug_id)

    def _parse_command(self, text: str) -> Tuple[str, str]:
        if not text.startswith("/"):
            return "", ""
        parts = text.split(None, 1)
        cmd_raw = parts[0][1:]
        args = parts[1].strip() if len(parts) > 1 else ""
        if "@" in cmd_raw:
            cmd_name, target_bot = cmd_raw.split("@", 1)
            if self._bot_username and target_bot.lower() != self._bot_username.lower():
                return "", ""
            return cmd_name.lower(), args
        return cmd_raw.lower(), args

    def _handle_message(self, msg: Dict[str, Any]) -> None:
        # Ignore our own bot messages and service events without payload
        sender = msg.get("from") or {}
        if int(sender.get("id") or 0) == self._bot_id and self._bot_id != 0:
            return

        chat = msg.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        chat_type = str(chat.get("type") or "group")
        chat_title = str(chat.get("title") or chat.get("username") or f"Chat {chat_id}")
        thread_id = msg.get("message_thread_id")
        if thread_id is not None:
            thread_id = int(thread_id)

        text = extract_message_text(msg)
        cmd, args = self._parse_command(text)
        if cmd:
            self._handle_command(cmd, args, msg, chat_id, chat_type, chat_title, thread_id)
            return

        # Auto-bind group/supergroup on first seen message if not explicitly unbound & no strict ALLOWED_CHAT_IDS
        if chat_type in ("group", "supergroup", "channel") and not self.cfg.allowed_chats:
            if not self.storage.has_chat_entry(chat_id, thread_id):
                self.storage.bind_chat(chat_id, title=chat_title, chat_type=chat_type, thread_id=None)

        if not self.storage.is_chat_enabled(chat_id, thread_id, self.cfg.allowed_chats):
            return

        media_items = extract_media_items(msg)
        if not text and not media_items:
            return  # service messages (joined/left/pinned/etc.)

        # Optional filter mode
        if self._capture_mode == "media_or_tag":
            has_tag = bool(BUG_TAG_RE.search(text))
            rep_id, _, _ = extract_reply_info(msg)
            is_reply_to_bug = rep_id is not None and self.storage.find_bug_by_message(chat_id, rep_id) is not None
            if not media_items and not has_tag and not is_reply_to_bug:
                return

        # Group Telegram albums (media_group_id) into a single BugRecord!
        mg_id = msg.get("media_group_id")
        if mg_id:
            key = f"{chat_id}:{mg_id}"
            with self._albums_lock:
                album = self._albums.get(key)
                if album is None:
                    album = PendingAlbum(key=key, chat_id=chat_id, thread_id=thread_id)
                    self._albums[key] = album
                album.messages.append(msg)
                album.last_seen = time.monotonic()
            return

        self._ingest_messages([msg])

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    def _handle_command(
        self,
        cmd: str,
        args: str,
        msg: Dict[str, Any],
        chat_id: int,
        chat_type: str,
        chat_title: str,
        thread_id: Optional[int],
    ) -> None:
        uid, _, _ = extract_author(msg)
        msg_id = int(msg.get("message_id") or 0)

        if cmd in ("start", "help"):
            self.tg.send_message(
                chat_id,
                (
                    "🐛 <b>Issekai Bug Connector Bot</b>\n\n"
                    "Добавь меня в чат с тестерами (дай права админа или отключи Privacy Mode в @BotFather) — "
                    "и я автоматически сохраню все тексты, фото, видео, кружочки, голосовые и файлы в приватный GitHub Vault для ИИ.\n\n"
                    "<b>Команды:</b>\n"
                    "• <code>/bind</code> — подключить этот чат (или топик)\n"
                    "• <code>/unbind</code> — остановить сбор в этом чате\n"
                    "• <code>/status</code> — состояние, хранилище и счётчики\n"
                    "• <code>/bugs [open|fixed|all]</code> — список последних багов\n"
                    "• <code>/fix &lt;id&gt; [комментарий]</code> — пометить баг исправленным\n"
                    "• <code>/mode all|media_or_tag</code> — переключить фильтр сбора\n"
                    "• <code>/export</code> — скачать ZIP-архив багов"
                ),
                reply_to_message_id=msg_id,
                message_thread_id=thread_id,
            )
            return

        if cmd == "bind":
            if not self._is_admin(chat_id, uid, chat_type):
                self.tg.send_message(chat_id, "⛔ Только админ может подключать чат.", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            b = self.storage.bind_chat(chat_id, title=chat_title, chat_type=chat_type, thread_id=thread_id)
            scope = f"топик <code>{thread_id}</code>" if thread_id is not None else "весь чат"
            self.tg.send_message(
                chat_id,
                f"✅ Подключено: <b>{html.escape(b.title)}</b> ({scope}). Все баги, видео, кружочки и голосовые теперь улетают в GitHub Vault!",
                reply_to_message_id=msg_id,
                message_thread_id=thread_id,
            )
            return

        if cmd == "unbind":
            if not self._is_admin(chat_id, uid, chat_type):
                self.tg.send_message(chat_id, "⛔ Только админ может отключать чат.", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            self.storage.unbind_chat(chat_id, thread_id=thread_id)
            self.tg.send_message(chat_id, "⏸ Сбор багов в этом чате приостановлен. Вернуть: /bind", reply_to_message_id=msg_id, message_thread_id=thread_id)
            return

        if cmd == "status":
            st = self.storage.stats()
            gh_state = f"✅ <code>{html.escape(self.cfg.github_data_repo)}</code>" if self.gh_client.enabled else "⚠️ GITHUB_TOKEN не задан (только локально)"
            if self.gh_worker.last_sync_ok is False:
                gh_state += f" (ошибка: {html.escape(self.gh_worker.last_sync_error[:80])})"
            active_chats = [c for c in self.storage.list_chats() if c.enabled]
            chat_enabled = self.storage.is_chat_enabled(chat_id, thread_id, self.cfg.allowed_chats)
            self.tg.send_message(
                chat_id,
                (
                    "📊 <b>Статус Bug Connector</b>\n\n"
                    f"• Текущий чат: {'🟢 записывается' if chat_enabled else '⚪ не подключён (/bind)'}\n"
                    f"• Режим сбора: <code>{html.escape(self._capture_mode)}</code>\n"
                    f"• Подключено чатов: <b>{len(active_chats)}</b>\n"
                    f"• GitHub Vault: {gh_state}\n"
                    f"• В очереди на выгрузку: <b>{self.gh_worker.pending_count()}</b>\n"
                    f"• Расшифровка речи (Gemini): {'🟢 ВКЛ' if self.transcriber.enabled else '⚪ ВЫКЛ (сырые .ogg/.mp4 всё равно сохраняются)'}\n\n"
                    f"🐛 <b>Баги:</b> всего <b>{st['total']}</b> | 🔴 открыто <b>{st['open']}</b> | 🟡 в работе <b>{st['in_progress']}</b> | ✅ исправлено <b>{st['fixed']}</b>\n"
                    f"📦 <b>Медиафайлов сохранено:</b> <b>{st['media']}</b>"
                ),
                reply_to_message_id=msg_id,
                message_thread_id=thread_id,
            )
            return

        if cmd == "bugs":
            flt = (args.split()[0].lower() if args else "active")
            if flt not in ("active", "open", "in_progress", "fixed", "wontfix", "all"):
                flt = "active"
            items = self.storage.list_bugs(status=flt, limit=15)
            if not items:
                self.tg.send_message(chat_id, f"📭 По фильтру <code>{flt}</code> багов нет.", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            lines = [f"🐛 <b>Баги ({flt}, последние {len(items)}):</b>", ""]
            for b in items:
                badge = STATUS_BADGES.get(b.status, b.status)
                snippet = b.text.strip() or (next((m.transcript for m in b.media if m.transcript), "")) or media_summary_icons(b)
                if len(snippet) > 65:
                    snippet = snippet[:62] + "..."
                lines.append(f"<code>#{b.bug_id:04d}</code> {badge} • <b>{html.escape(b.author_name)}</b> ({html.escape(media_summary_icons(b))}): {html.escape(snippet)}")
            self.tg.send_message(chat_id, "\n".join(lines), reply_to_message_id=msg_id, message_thread_id=thread_id)
            return

        if cmd in ("fix", "status_set"):
            if not self._is_admin(chat_id, uid, chat_type):
                self.tg.send_message(chat_id, "⛔ Только админ может менять статус багов.", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            parts = args.split(None, 1)
            if not parts:
                self.tg.send_message(chat_id, "Использование: <code>/fix 12 Починил баг</code>", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            raw_id = parts[0].lstrip("#")
            note = parts[1].strip() if len(parts) > 1 else ""
            try:
                bid = int(raw_id)
            except ValueError:
                self.tg.send_message(chat_id, "⚠️ Укажи числовой ID бага, например: <code>/fix 12</code>", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            bug = self.storage.update_bug_status(bid, "fixed", note)
            if not bug:
                self.tg.send_message(chat_id, f"⚠️ Баг <code>#{bid:04d}</code> не найден.", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            self.gh_worker.enqueue_bug(bug.bug_id)
            if bug.message_ids:
                self.tg.set_message_reaction(bug.chat_id, bug.message_ids[0], "👍")
            extra = f"\n📝 {html.escape(note)}" if note else ""
            self.tg.send_message(chat_id, f"✅ Баг <code>#{bug.bug_id:04d}</code> помечен как <b>FIXED</b>!{extra}", reply_to_message_id=msg_id, message_thread_id=thread_id)
            return

        if cmd == "mode":
            if not self._is_admin(chat_id, uid, chat_type):
                self.tg.send_message(chat_id, "⛔ Только админ может менять режим.", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            new_mode = args.strip().lower()
            if new_mode not in ("all", "media_or_tag"):
                self.tg.send_message(
                    chat_id,
                    f"Текущий режим: <code>{self._capture_mode}</code>\nДоступно: <code>/mode all</code> или <code>/mode media_or_tag</code>",
                    reply_to_message_id=msg_id,
                    message_thread_id=thread_id,
                )
                return
            self._capture_mode = new_mode
            self.storage.set_setting("capture_mode", new_mode)
            self.tg.send_message(chat_id, f"✅ Режим сбора изменён на <code>{new_mode}</code>.", reply_to_message_id=msg_id, message_thread_id=thread_id)
            return

        if cmd == "export":
            if not self._is_admin(chat_id, uid, chat_type):
                self.tg.send_message(chat_id, "⛔ Только админ может делать экспорт.", reply_to_message_id=msg_id, message_thread_id=thread_id)
                return
            zip_path = self.cfg.data_dir / "bugs_export.zip"
            bugs_dir = self.cfg.data_dir / "bugs"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                if self.storage.state_path.exists():
                    zf.write(self.storage.state_path, "state.json")
                if bugs_dir.exists():
                    for p in bugs_dir.rglob("*"):
                        if p.is_file():
                            zf.write(p, p.relative_to(self.cfg.data_dir))
            ok = self.tg.send_document(chat_id, zip_path, caption="📦 Экспорт базы багов", message_thread_id=thread_id)
            if not ok:
                self.tg.send_message(chat_id, "⚠️ Не удалось отправить ZIP (возможно, архив > 50 МБ — все файлы уже в GitHub Vault).", reply_to_message_id=msg_id, message_thread_id=thread_id)

    # ------------------------------------------------------------------
    # Album Flush & Bug Ingestion
    # ------------------------------------------------------------------
    def _flush_ready_albums(self, force: bool = False) -> None:
        now = time.monotonic()
        ready: List[PendingAlbum] = []
        with self._albums_lock:
            keys_to_pop = [
                k for k, alb in self._albums.items()
                if force or (now - alb.last_seen) >= self.cfg.album_debounce_sec
            ]
            for k in keys_to_pop:
                ready.append(self._albums.pop(k))
        for alb in ready:
            try:
                self._ingest_messages(alb.messages)
            except Exception as exc:
                logger.exception("Failed ingesting album %s: %s", alb.key, exc)

    def _ingest_messages(self, msgs: List[Dict[str, Any]]) -> None:
        if not msgs:
            return
        msgs = sorted(msgs, key=lambda m: int(m.get("message_id") or 0))
        first = msgs[0]
        chat = first.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        chat_title = str(chat.get("title") or chat.get("username") or f"Chat {chat_id}")
        thread_id = first.get("message_thread_id")
        if thread_id is not None:
            thread_id = int(thread_id)

        # Deduplicate already-ingested message_id (e.g. after crash before offset save)
        first_mid = int(first.get("message_id") or 0)
        if first_mid and self.storage.find_bug_by_message(chat_id, first_mid) is not None:
            return

        author_id, author_name, author_username = extract_author(first)
        created_iso = extract_message_iso(first)
        forwarded_from = extract_forward_origin(first)
        rep_mid, rep_author, rep_excerpt = extract_reply_info(first)
        rep_bug = self.storage.find_bug_by_message(chat_id, rep_mid) if rep_mid is not None else None

        texts = [extract_message_text(m) for m in msgs]
        combined_text = "\n".join(t for t in texts if t).strip()

        raw_media: List[MediaItem] = []
        msg_ids: List[int] = []
        for m in msgs:
            mid = int(m.get("message_id") or 0)
            if mid:
                msg_ids.append(mid)
            raw_media.extend(extract_media_items(m))

        bug_id = self.storage.allocate_bug_id()
        bug = BugRecord(
            bug_id=bug_id,
            created_at_iso=created_iso,
            chat_id=chat_id,
            chat_title=chat_title,
            thread_id=thread_id,
            message_ids=msg_ids,
            author_id=author_id,
            author_name=author_name,
            author_username=author_username,
            text=combined_text,
            reply_to_message_id=rep_mid,
            reply_to_author=rep_author,
            reply_to_excerpt=rep_excerpt,
            reply_to_bug_id=rep_bug.bug_id if rep_bug else None,
            forwarded_from=forwarded_from,
            media=raw_media,
            status="open",
            updated_at_iso=utc_now_iso(),
        )
        bug.ensure_report_path()

        # Download media files & optionally transcribe voice/audio/video_note
        max_bytes = self.cfg.max_media_mb * 1024 * 1024
        for idx, item in enumerate(bug.media, start=1):
            if not item.file_id:
                item.skip_reason = "missing file_id"
                continue
            if item.file_size > max_bytes:
                item.skip_reason = f"файл слишком большой ({item.file_size / (1024*1024):.1f} МБ > лимита {self.cfg.max_media_mb} МБ Bot API)"
                continue
            try:
                finfo = self.tg.get_file(item.file_id)
                remote_path = str(finfo.get("file_path") or "")
                if not remote_path:
                    item.skip_reason = "Telegram не вернул file_path"
                    continue
                ext = resolve_extension(item.kind, item.file_name or remote_path, item.mime_type)
                base_stem = Path(item.file_name).stem if item.file_name else item.kind
                filename = f"{idx:02d}_{item.kind}_{base_stem[:32]}{ext}"
                rel_path = f"{bug.folder_rel_path}/media/{filename}"
                dest_path = self.cfg.data_dir / rel_path
                actual_size = self.tg.download_file(remote_path, dest_path, max_bytes=max_bytes)
                item.file_size = actual_size
                item.vault_rel_path = rel_path
                item.downloaded = True

                # Optional instant Gemini transcription for voice / audio / кружочки
                if self.transcriber.enabled:
                    tr = self.transcriber.transcribe(dest_path, item.kind, item.mime_type)
                    if tr:
                        item.transcript = tr
            except Exception as exc:
                logger.warning("Media download failed for bug #%04d (%s): %s", bug.bug_id, item.kind, exc)
                item.skip_reason = f"ошибка скачивания: {str(exc)[:100]}"

        self.storage.save_bug(bug)
        self.gh_worker.enqueue_bug(bug.bug_id)
        logger.info("Captured Bug #%04d from %s (%d media, chat=%s)", bug.bug_id, bug.author_name, len(bug.media), chat_id)

        if self.cfg.react_on_capture and msg_ids:
            self.tg.set_message_reaction(chat_id, msg_ids[0], "👀")
        if self.cfg.reply_on_capture and msg_ids:
            self.tg.send_message(
                chat_id,
                f"🐛 Сохранено как <code>#{bug.bug_id:04d}</code> ({html.escape(media_summary_icons(bug))})",
                reply_to_message_id=msg_ids[0],
                message_thread_id=thread_id,
            )
