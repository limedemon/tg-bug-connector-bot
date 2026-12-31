from __future__ import annotations

import base64
import json
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from models import BugRecord, render_index_md, render_report_md
from storage import BugStorage

logger = logging.getLogger("github_sync")


class GitHubVaultClient:
    """Pure-HTTP GitHub Contents API client (works on Bothost without needing git CLI installed!)."""

    def __init__(self, token: str, repo: str, branch: str = "main"):
        self.token = token.strip()
        self.repo = repo.strip().strip("/")
        self.branch = branch.strip() or "main"
        self._session = requests.Session()
        if self.token:
            self._session.headers.update(
                {
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "IssekaiBugConnectorBot/1.0",
                }
            )

    @property
    def enabled(self) -> bool:
        return bool(self.token and "/" in self.repo)

    def _url(self, rel_path: str) -> str:
        clean = rel_path.replace("\\", "/").lstrip("/")
        return f"https://api.github.com/repos/{self.repo}/contents/{clean}"

    def verify_connection(self) -> Tuple[bool, str]:
        if not self.enabled:
            return False, "GITHUB_TOKEN не задан (работает только локальное сохранение)"
        try:
            r = self._session.get(f"https://api.github.com/repos/{self.repo}", timeout=15.0)
            if r.status_code == 200:
                info = r.json()
                vis = "PRIVATE" if info.get("private") else "PUBLIC"
                return True, f"Подключён к {self.repo} ({vis}, branch={self.branch})"
            return False, f"GitHub HTTP {r.status_code}: {r.text[:140]}"
        except Exception as exc:
            return False, f"Ошибка подключения к GitHub: {exc}"

    def get_file(self, rel_path: str) -> Tuple[Optional[bytes], Optional[str]]:
        if not self.enabled:
            return None, None
        resp = self._session.get(self._url(rel_path), params={"ref": self.branch}, timeout=20.0)
        if resp.status_code == 404:
            return None, None
        resp.raise_for_status()
        data = resp.json()
        sha = data.get("sha")
        content_b64 = data.get("content")
        if content_b64:
            return base64.b64decode(content_b64), sha
        # Large files (>1MB) come via download_url
        dl_url = data.get("download_url")
        if dl_url:
            raw = self._session.get(dl_url, timeout=30.0)
            raw.raise_for_status()
            return raw.content, sha
        return None, sha

    def put_file(self, rel_path: str, content: bytes, message: str, max_retries: int = 3) -> bool:
        if not self.enabled:
            return False
        b64 = base64.b64encode(content).decode("ascii")
        url = self._url(rel_path)

        for attempt in range(max_retries):
            sha: Optional[str] = None
            try:
                head = self._session.get(url, params={"ref": self.branch}, timeout=15.0)
                if head.status_code == 200:
                    sha = head.json().get("sha")
            except Exception:
                pass

            payload: Dict[str, Any] = {
                "message": message,
                "content": b64,
                "branch": self.branch,
            }
            if sha:
                payload["sha"] = sha

            resp = self._session.put(url, json=payload, timeout=60.0)
            if resp.status_code in (200, 201):
                return True
            if resp.status_code in (409, 422) and attempt < max_retries - 1:
                time.sleep(0.8 * (attempt + 1))
                continue
            logger.error("GitHub put_file(%s) failed HTTP %s: %s", rel_path, resp.status_code, resp.text[:220])
            return False
        return False

    def delete_file(self, rel_path: str, sha: str, message: str) -> bool:
        if not self.enabled:
            return False
        resp = self._session.delete(
            self._url(rel_path),
            json={"message": message, "sha": sha, "branch": self.branch},
            timeout=20.0,
        )
        return resp.status_code in (200, 204)

    def list_dir(self, rel_dir: str) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        resp = self._session.get(self._url(rel_dir), params={"ref": self.branch}, timeout=15.0)
        if resp.status_code == 404:
            return []
        if resp.status_code != 200:
            return []
        data = resp.json()
        return data if isinstance(data, list) else []

    def fetch_remote_state(self) -> Optional[Dict[str, Any]]:
        raw, _ = self.get_file("bugs/state.json")
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:
            logger.warning("Failed to parse remote bugs/state.json: %s", exc)
            return None


class GitHubSyncWorker:
    """Async background worker that uploads captured bugs & media to GitHub Vault
    and polls outbox/ notifications written by Antigravity connector.py."""

    def __init__(
        self,
        client: GitHubVaultClient,
        storage: BugStorage,
        outbox_poll_sec: int = 25,
        on_outbox_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.client = client
        self.storage = storage
        self.outbox_poll_sec = max(10, outbox_poll_sec)
        self.on_outbox_event = on_outbox_event
        self._q: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_sync_ok: Optional[bool] = None
        self.last_sync_error: str = ""
        self.uploaded_files: set[str] = set()

    def start(self) -> None:
        if not self.client.enabled:
            return
        self._thread = threading.Thread(target=self._run, name="GitHubSyncWorker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._q.put(("stop", None))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def pending_count(self) -> int:
        return self._q.qsize()

    def enqueue_bug(self, bug_id: int) -> None:
        if self.client.enabled:
            self._q.put(("bug", bug_id))

    def enqueue_full_index(self) -> None:
        if self.client.enabled:
            self._q.put(("index", None))

    def _sync_bug(self, bug_id: int) -> None:
        bug = self.storage.get_bug(bug_id)
        if not bug:
            return
        bug.ensure_report_path()

        # 1. Upload downloaded binary media files first
        for m in bug.media:
            if m.downloaded and m.vault_rel_path and m.vault_rel_path not in self.uploaded_files:
                local_file = self.storage.data_dir / m.vault_rel_path
                if local_file.exists():
                    ok = self.client.put_file(
                        m.vault_rel_path,
                        local_file.read_bytes(),
                        f"bug #{bug.bug_id:04d}: add {m.kind} ({m.file_name or Path(m.vault_rel_path).name})",
                    )
                    if ok:
                        self.uploaded_files.add(m.vault_rel_path)

        # 2. Upload bug Markdown report
        report_md = render_report_md(bug).encode("utf-8")
        self.client.put_file(bug.report_rel_path, report_md, f"bug #{bug.bug_id:04d}: update report")

        # 3. Upload state.json & INDEX.md
        self._sync_index_and_state(f"bug #{bug.bug_id:04d}: sync index ({bug.status})")

    def _sync_index_and_state(self, commit_msg: str) -> None:
        state_bytes = json.dumps(self.storage.export_state_dict(), ensure_ascii=False, indent=2).encode("utf-8")
        ok1 = self.client.put_file("bugs/state.json", state_bytes, commit_msg)

        bugs = list(self.storage.bugs.values())
        chats = self.storage.list_chats()
        index_bytes = render_index_md(bugs, chats).encode("utf-8")
        ok2 = self.client.put_file("bugs/INDEX.md", index_bytes, commit_msg)

        self.last_sync_ok = ok1 and ok2
        self.last_sync_error = "" if self.last_sync_ok else "Failed to push state.json/INDEX.md"

    def _poll_outbox(self) -> None:
        entries = self.client.list_dir("outbox")
        if not entries:
            return
        for item in entries:
            name = str(item.get("name") or "")
            if not name.endswith(".json"):
                continue
            rel_path = f"outbox/{name}"
            sha = str(item.get("sha") or "")
            raw, fetched_sha = self.client.get_file(rel_path)
            if not raw:
                continue
            try:
                event = json.loads(raw.decode("utf-8"))
                # Keep local status synced with remote outbox action
                bid = event.get("bug_id")
                st = event.get("status")
                note = str(event.get("note") or "")
                if isinstance(bid, int) and isinstance(st, str):
                    try:
                        self.storage.update_bug_status(bid, st, note)
                    except Exception:
                        pass
                if self.on_outbox_event:
                    self.on_outbox_event(event)
                self.client.delete_file(rel_path, fetched_sha or sha, f"outbox: processed {name}")
            except Exception as exc:
                logger.warning("Failed processing outbox/%s: %s", name, exc)

    def _run(self) -> None:
        last_outbox = 0.0
        while not self._stop.is_set():
            try:
                kind, payload = self._q.get(timeout=2.0)
                if kind == "stop":
                    break
                if kind == "bug":
                    self._sync_bug(int(payload))
                elif kind == "index":
                    self._sync_index_and_state("sync: manual index update")
                self._q.task_done()
            except queue.Empty:
                pass
            except Exception as exc:
                self.last_sync_ok = False
                self.last_sync_error = str(exc)
                logger.exception("GitHubSyncWorker error: %s", exc)

            now = time.monotonic()
            if now - last_outbox >= self.outbox_poll_sec:
                last_outbox = now
                try:
                    self._poll_outbox()
                except Exception as exc:
                    logger.warning("Outbox poll error: %s", exc)
