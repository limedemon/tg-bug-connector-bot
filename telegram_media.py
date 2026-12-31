from __future__ import annotations

import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from models import MediaItem

SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")

MIME_EXT_OVERRIDES = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/wav": ".wav",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "text/plain": ".txt",
    "application/json": ".json",
    "application/pdf": ".pdf",
}

KIND_DEFAULT_EXT = {
    "photo": ".jpg",
    "video": ".mp4",
    "video_note": ".mp4",
    "voice": ".ogg",
    "audio": ".mp3",
    "animation": ".mp4",
    "document": ".bin",
    "sticker": ".webp",
}


def sanitize_filename(name: str, fallback: str) -> str:
    clean = Path(name).name.strip() if name else ""
    clean = SAFE_NAME_RE.sub("_", clean).strip("._")
    if not clean:
        return fallback
    return clean[:80]


def resolve_extension(kind: str, orig_name: str = "", mime_type: str = "") -> str:
    if orig_name:
        suf = Path(orig_name).suffix.lower()
        if suf and len(suf) <= 8 and re.match(r"^\.[a-z0-9]+$", suf):
            return suf
    if mime_type:
        low = mime_type.lower().split(";")[0].strip()
        if low in MIME_EXT_OVERRIDES:
            return MIME_EXT_OVERRIDES[low]
        guessed = mimetypes.guess_extension(low)
        if guessed:
            return guessed
    return KIND_DEFAULT_EXT.get(kind, ".bin")


def extract_author(msg: Dict[str, Any]) -> Tuple[int, str, str]:
    user = msg.get("from") or msg.get("sender_chat") or {}
    uid = int(user.get("id") or 0)
    first = str(user.get("first_name") or user.get("title") or "").strip()
    last = str(user.get("last_name") or "").strip()
    full_name = (f"{first} {last}").strip() or str(user.get("username") or f"User_{uid}")
    username = str(user.get("username") or "").strip()
    return uid, full_name, username


def extract_message_text(msg: Dict[str, Any]) -> str:
    return str(msg.get("text") or msg.get("caption") or "").strip()


def extract_message_iso(msg: Dict[str, Any]) -> str:
    ts = msg.get("date")
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def extract_forward_origin(msg: Dict[str, Any]) -> str:
    fo = msg.get("forward_origin")
    if isinstance(fo, dict):
        ftype = fo.get("type")
        if ftype == "user":
            u = fo.get("sender_user") or {}
            name = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
            un = u.get("username")
            return f"{name} (@{un})" if un else (name or "Forwarded user")
        if ftype == "hidden_user":
            return str(fo.get("sender_user_name") or "Hidden user")
        if ftype in ("chat", "channel"):
            ch = fo.get("sender_chat") or fo.get("chat") or {}
            return str(ch.get("title") or ch.get("username") or ftype)
    # Legacy Bot API fields
    if isinstance(msg.get("forward_from"), dict):
        u = msg["forward_from"]
        return f"{u.get('first_name', '')} {u.get('last_name', '')}".strip() or "Forwarded user"
    if msg.get("forward_sender_name"):
        return str(msg["forward_sender_name"])
    if isinstance(msg.get("forward_from_chat"), dict):
        return str(msg["forward_from_chat"].get("title") or "Forwarded chat")
    return ""


def extract_reply_info(msg: Dict[str, Any]) -> Tuple[Optional[int], str, str]:
    rep = msg.get("reply_to_message")
    if not isinstance(rep, dict):
        return None, "", ""
    rep_id = int(rep.get("message_id") or 0) or None
    _, author_name, author_un = extract_author(rep)
    author_disp = f"{author_name} (@{author_un})" if author_un else author_name
    excerpt = extract_message_text(rep)
    if not excerpt:
        rep_media = extract_media_items(rep)
        if rep_media:
            excerpt = f"[{rep_media[0].kind}]"
    if len(excerpt) > 180:
        excerpt = excerpt[:177] + "..."
    return rep_id, author_disp, excerpt


def extract_media_items(msg: Dict[str, Any]) -> List[MediaItem]:
    """Extracts EVERY supported Telegram media type (photo, video, video_note/кружочек, voice, audio, animation, document, sticker)."""
    items: List[MediaItem] = []

    if isinstance(msg.get("photo"), list) and msg["photo"]:
        best = max(msg["photo"], key=lambda p: int(p.get("file_size") or 0) or (int(p.get("width") or 0) * int(p.get("height") or 0)))
        items.append(
            MediaItem(
                kind="photo",
                file_id=str(best.get("file_id") or ""),
                file_unique_id=str(best.get("file_unique_id") or ""),
                file_name="photo.jpg",
                mime_type="image/jpeg",
                file_size=int(best.get("file_size") or 0),
                width=int(best.get("width") or 0),
                height=int(best.get("height") or 0),
            )
        )

    if isinstance(msg.get("video"), dict):
        v = msg["video"]
        mime = str(v.get("mime_type") or "video/mp4")
        ext = resolve_extension("video", str(v.get("file_name") or ""), mime)
        fname = sanitize_filename(str(v.get("file_name") or ""), f"video{ext}")
        items.append(
            MediaItem(
                kind="video",
                file_id=str(v.get("file_id") or ""),
                file_unique_id=str(v.get("file_unique_id") or ""),
                file_name=fname,
                mime_type=mime,
                file_size=int(v.get("file_size") or 0),
                duration=int(v.get("duration") or 0),
                width=int(v.get("width") or 0),
                height=int(v.get("height") or 0),
            )
        )

    if isinstance(msg.get("video_note"), dict):
        vn = msg["video_note"]
        length = int(vn.get("length") or 0)
        items.append(
            MediaItem(
                kind="video_note",
                file_id=str(vn.get("file_id") or ""),
                file_unique_id=str(vn.get("file_unique_id") or ""),
                file_name="circle_video_note.mp4",
                mime_type="video/mp4",
                file_size=int(vn.get("file_size") or 0),
                duration=int(vn.get("duration") or 0),
                width=length,
                height=length,
            )
        )

    if isinstance(msg.get("voice"), dict):
        vc = msg["voice"]
        mime = str(vc.get("mime_type") or "audio/ogg")
        ext = resolve_extension("voice", "", mime)
        items.append(
            MediaItem(
                kind="voice",
                file_id=str(vc.get("file_id") or ""),
                file_unique_id=str(vc.get("file_unique_id") or ""),
                file_name=f"voice{ext}",
                mime_type=mime,
                file_size=int(vc.get("file_size") or 0),
                duration=int(vc.get("duration") or 0),
            )
        )

    if isinstance(msg.get("audio"), dict):
        au = msg["audio"]
        mime = str(au.get("mime_type") or "audio/mpeg")
        ext = resolve_extension("audio", str(au.get("file_name") or ""), mime)
        fname = sanitize_filename(str(au.get("file_name") or au.get("title") or ""), f"audio{ext}")
        if not Path(fname).suffix:
            fname += ext
        items.append(
            MediaItem(
                kind="audio",
                file_id=str(au.get("file_id") or ""),
                file_unique_id=str(au.get("file_unique_id") or ""),
                file_name=fname,
                mime_type=mime,
                file_size=int(au.get("file_size") or 0),
                duration=int(au.get("duration") or 0),
            )
        )

    if isinstance(msg.get("animation"), dict):
        an = msg["animation"]
        mime = str(an.get("mime_type") or "video/mp4")
        ext = resolve_extension("animation", str(an.get("file_name") or ""), mime)
        fname = sanitize_filename(str(an.get("file_name") or ""), f"animation{ext}")
        items.append(
            MediaItem(
                kind="animation",
                file_id=str(an.get("file_id") or ""),
                file_unique_id=str(an.get("file_unique_id") or ""),
                file_name=fname,
                mime_type=mime,
                file_size=int(an.get("file_size") or 0),
                duration=int(an.get("duration") or 0),
                width=int(an.get("width") or 0),
                height=int(an.get("height") or 0),
            )
        )

    # Telegram sends animation alongside document for GIFs — avoid duplicating the exact same file_unique_id!
    if isinstance(msg.get("document"), dict):
        doc = msg["document"]
        fuid = str(doc.get("file_unique_id") or "")
        if not any(existing.file_unique_id == fuid and fuid for existing in items):
            mime = str(doc.get("mime_type") or "application/octet-stream")
            ext = resolve_extension("document", str(doc.get("file_name") or ""), mime)
            fname = sanitize_filename(str(doc.get("file_name") or ""), f"document{ext}")
            if not Path(fname).suffix:
                fname += ext
            items.append(
                MediaItem(
                    kind="document",
                    file_id=str(doc.get("file_id") or ""),
                    file_unique_id=fuid,
                    file_name=fname,
                    mime_type=mime,
                    file_size=int(doc.get("file_size") or 0),
                )
            )

    if isinstance(msg.get("sticker"), dict) and not items:
        st = msg["sticker"]
        is_vid = bool(st.get("is_video"))
        is_anim = bool(st.get("is_animated"))
        ext = ".webm" if is_vid else (".tgs" if is_anim else ".webp")
        mime = "video/webm" if is_vid else ("application/x-tgsticker" if is_anim else "image/webp")
        items.append(
            MediaItem(
                kind="sticker",
                file_id=str(st.get("file_id") or ""),
                file_unique_id=str(st.get("file_unique_id") or ""),
                file_name=f"sticker{ext}",
                mime_type=mime,
                file_size=int(st.get("file_size") or 0),
                width=int(st.get("width") or 0),
                height=int(st.get("height") or 0),
            )
        )

    return items
