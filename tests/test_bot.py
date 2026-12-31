from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import BugRecord, MediaItem, render_index_md, render_report_md
from storage import BugStorage
from telegram_media import extract_author, extract_forward_origin, extract_media_items, extract_reply_info


class TestTelegramMediaExtraction(unittest.TestCase):
    def test_extracts_all_media_types(self) -> None:
        # Photo (picks largest)
        photo_msg = {
            "photo": [
                {"file_id": "small", "file_unique_id": "s1", "width": 100, "height": 100, "file_size": 1000},
                {"file_id": "large", "file_unique_id": "l1", "width": 1280, "height": 720, "file_size": 85000},
            ]
        }
        items = extract_media_items(photo_msg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "photo")
        self.assertEqual(items[0].file_id, "large")

        # Video note (кружочек)
        vn_msg = {"video_note": {"file_id": "vn1", "file_unique_id": "vnu1", "length": 384, "duration": 14, "file_size": 520000}}
        items = extract_media_items(vn_msg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "video_note")
        self.assertEqual(items[0].file_name, "circle_video_note.mp4")
        self.assertEqual(items[0].duration, 14)

        # Voice
        voice_msg = {"voice": {"file_id": "vc1", "file_unique_id": "vcu1", "duration": 9, "mime_type": "audio/ogg", "file_size": 42000}}
        items = extract_media_items(voice_msg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "voice")
        self.assertTrue(items[0].file_name.endswith(".ogg"))

        # Video + Audio + Document
        video_msg = {"video": {"file_id": "vid1", "file_unique_id": "v1", "file_name": "bug_clip.mp4", "mime_type": "video/mp4", "duration": 22}}
        self.assertEqual(extract_media_items(video_msg)[0].kind, "video")

        audio_msg = {"audio": {"file_id": "au1", "file_unique_id": "a1", "title": "sound_bug", "mime_type": "audio/mpeg", "duration": 5}}
        self.assertEqual(extract_media_items(audio_msg)[0].kind, "audio")

        # Animation + duplicate document with same file_unique_id must NOT duplicate
        gif_msg = {
            "animation": {"file_id": "an1", "file_unique_id": "same_uid", "mime_type": "video/mp4"},
            "document": {"file_id": "doc1", "file_unique_id": "same_uid", "mime_type": "video/mp4"},
        }
        items = extract_media_items(gif_msg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, "animation")

    def test_author_reply_and_forward_extraction(self) -> None:
        msg = {
            "from": {"id": 42, "first_name": "Tester", "last_name": "One", "username": "tester1"},
            "forward_origin": {"type": "user", "sender_user": {"first_name": "Player", "username": "pl1"}},
            "reply_to_message": {
                "message_id": 99,
                "from": {"id": 7, "first_name": "Dev"},
                "caption": "Вот тут гоблин застрял в заборе",
            },
        }
        uid, name, un = extract_author(msg)
        self.assertEqual((uid, name, un), (42, "Tester One", "tester1"))
        self.assertIn("Player", extract_forward_origin(msg))
        rep_id, rep_author, rep_ex = extract_reply_info(msg)
        self.assertEqual(rep_id, 99)
        self.assertEqual(rep_author, "Dev")
        self.assertIn("гоблин", rep_ex)


class TestStorageAndMarkdown(unittest.TestCase):
    def test_save_merge_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = BugStorage(Path(tmp))
            st.bind_chat(-10012345, "Testers Chat", "supergroup", thread_id=None)
            self.assertTrue(st.is_chat_enabled(-10012345, None, set()))

            bid = st.allocate_bug_id()
            bug = BugRecord(
                bug_id=bid,
                created_at_iso="2026-12-31T12:00:00Z",
                chat_id=-10012345,
                chat_title="Testers Chat",
                message_ids=[101, 102],
                author_id=55,
                author_name="Alex",
                author_username="alex_qa",
                text="Слайм проваливается под мост на Arena_River",
                media=[
                    MediaItem(
                        kind="video_note",
                        file_id="vn_abc",
                        file_name="01_video_note_circle.mp4",
                        mime_type="video/mp4",
                        file_size=420000,
                        duration=12,
                        vault_rel_path="bugs/2026-12-31/bug_0001/media/01_video_note_circle.mp4",
                        downloaded=True,
                        transcript="Смотри, вот я стою на мосту и слайм упал вниз",
                    )
                ],
            )
            report_path = st.save_bug(bug)
            self.assertTrue(report_path.exists())
            md = render_report_md(bug)
            self.assertIn("Bug #0001", md)
            self.assertIn("Кружочек", md)
            self.assertIn("слайм упал вниз", md)

            idx_md = render_index_md(list(st.bugs.values()), st.list_chats())
            self.assertIn("#0001", idx_md)

            # Verify remote merge updates status when newer
            exported = st.export_state_dict()
            exported["bugs"][0]["status"] = "fixed"
            exported["bugs"][0]["resolution_note"] = "Починил коллизию моста"
            exported["bugs"][0]["updated_at_iso"] = "2026-12-31T13:00:00Z"
            st.merge_remote_state(exported)
            self.assertEqual(st.get_bug(1).status, "fixed")
            self.assertEqual(st.get_bug(1).resolution_note, "Починил коллизию моста")

            # Reload from disk preserves everything
            st2 = BugStorage(Path(tmp))
            self.assertEqual(st2.next_bug_id, 2)
            self.assertEqual(st2.find_bug_by_message(-10012345, 102).bug_id, 1)


if __name__ == "__main__":
    unittest.main()
