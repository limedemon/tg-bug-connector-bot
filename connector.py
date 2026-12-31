#!/usr/bin/env python3
"""
Antigravity Local Bug Vault Connector CLI.
Pulls all tester bug reports & media (text, photos, videos, кружочки video_note,
voice/audio, files) from the private GitHub Vault (`limedemon/tg-bug-vault`)
via GitHub CLI (`gh api`), prints local file paths for direct AI multimodal review,
and lets the AI/developer mark bugs fixed (with optional reply into the Telegram chat!).

Usage:
    python connector.py pull
    python connector.py list [--status active|open|fixed|all] [--limit 30]
    python connector.py show <bug_id>
    python connector.py mark <bug_id> <open|in_progress|fixed|wontfix> [--note "..."] [--notify]
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

from models import (
    BugRecord,
    STATUS_BADGES,
    VALID_STATUSES,
    media_summary_icons,
    render_index_md,
    render_report_md,
    utc_now_iso,
)

DEFAULT_VAULT_REPO = "limedemon/tg-bug-vault"
DEFAULT_VAULT_BRANCH = "main"
DEFAULT_VAULT_DIR = Path(__file__).resolve().parent / "vault"


def _vault_repo() -> str:
    return (os.getenv("GITHUB_DATA_REPO") or DEFAULT_VAULT_REPO).strip()


def _vault_branch() -> str:
    return (os.getenv("GITHUB_DATA_BRANCH") or DEFAULT_VAULT_BRANCH).strip() or "main"


def _vault_dir() -> Path:
    custom = (os.getenv("BUG_VAULT_DIR") or "").strip()
    return Path(custom) if custom else DEFAULT_VAULT_DIR


def _gh_api_get(endpoint: str, retries: int = 4) -> Optional[Dict[str, Any]]:
    last_err = ""
    for attempt in range(retries):
        res = subprocess.run(
            ["gh", "api", endpoint],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if res.returncode == 0:
            return json.loads(res.stdout)
        err_all = (res.stderr + res.stdout).strip()
        if "404" in err_all:
            return None
        last_err = err_all
        if attempt < retries - 1:
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"gh api GET {endpoint} failed: {last_err}")


def _gh_api_get_raw_bytes(repo: str, rel_path: str, branch: str) -> Tuple[Optional[bytes], Optional[str]]:
    clean = rel_path.replace("\\", "/").lstrip("/")
    data = _gh_api_get(f"repos/{repo}/contents/{clean}?ref={branch}")
    if not data:
        return None, None
    sha = data.get("sha")
    if data.get("content"):
        return base64.b64decode(data["content"]), sha
    # Large files (>1 MB) use git blob endpoint (works cleanly over api.github.com!)
    if sha:
        blob = _gh_api_get(f"repos/{repo}/git/blobs/{sha}")
        if blob and blob.get("content"):
            return base64.b64decode(blob["content"]), sha
    return None, sha


def _gh_api_put_file(repo: str, rel_path: str, branch: str, content: bytes, message: str, retries: int = 4) -> None:
    clean = rel_path.replace("\\", "/").lstrip("/")
    last_err = ""
    for attempt in range(retries):
        existing = _gh_api_get(f"repos/{repo}/contents/{clean}?ref={branch}")
        payload: Dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content).decode("ascii"),
            "branch": branch,
        }
        if existing and existing.get("sha"):
            payload["sha"] = existing["sha"]

        res = subprocess.run(
            ["gh", "api", "--method", "PUT", f"repos/{repo}/contents/{clean}", "--input", "-"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if res.returncode == 0:
            return
        last_err = (res.stderr + res.stdout).strip()
        if attempt < retries - 1:
            time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"gh api PUT {clean} failed: {last_err}")


def pull_vault(vault_dir: Path, repo: str, branch: str, download_media: bool = True) -> int:
    """Downloads latest bugs/state.json, INDEX.md, reports, and any missing media files from private Vault."""
    vault_dir.mkdir(parents=True, exist_ok=True)
    raw_state, _ = _gh_api_get_raw_bytes(repo, "bugs/state.json", branch)
    if not raw_state:
        print(f"[connector] Remote {repo}/bugs/state.json not found yet (vault is empty).")
        return 0

    state_path = vault_dir / "bugs" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_bytes(raw_state)

    raw_index, _ = _gh_api_get_raw_bytes(repo, "bugs/INDEX.md", branch)
    if raw_index:
        (vault_dir / "bugs" / "INDEX.md").write_bytes(raw_index)

    state_obj = json.loads(raw_state.decode("utf-8-sig"))
    bugs = [BugRecord.from_dict(item) for item in (state_obj.get("bugs") or []) if isinstance(item, dict)]

    downloaded_cnt = 0
    for b in bugs:
        b.ensure_report_path()
        rep_local = vault_dir / b.report_rel_path
        rep_local.parent.mkdir(parents=True, exist_ok=True)
        rep_local.write_text(render_report_md(b), encoding="utf-8")

        if download_media:
            for m in b.media:
                if m.downloaded and m.vault_rel_path:
                    local_media = vault_dir / m.vault_rel_path
                    if not local_media.exists():
                        raw_m, _ = _gh_api_get_raw_bytes(repo, m.vault_rel_path, branch)
                        if raw_m is not None:
                            local_media.parent.mkdir(parents=True, exist_ok=True)
                            local_media.write_bytes(raw_m)
                            downloaded_cnt += 1

    print(f"[connector] Synced {repo} -> {vault_dir} (bugs={len(bugs)}, new_media={downloaded_cnt})")
    return len(bugs)


def load_bugs(vault_dir: Path) -> Tuple[Dict[str, Any], List[BugRecord]]:
    state_file = vault_dir / "bugs" / "state.json"
    if not state_file.exists():
        return {"schema_version": 1, "next_bug_id": 1, "bugs": []}, []
    raw = json.loads(state_file.read_text(encoding="utf-8-sig"))
    bugs = [BugRecord.from_dict(item) for item in (raw.get("bugs") or []) if isinstance(item, dict)]
    return raw, bugs


def cmd_pull(_args: argparse.Namespace) -> None:
    vault_dir = _vault_dir()
    pull_vault(vault_dir, _vault_repo(), _vault_branch(), download_media=True)
    _, bugs = load_bugs(vault_dir)
    open_cnt = sum(1 for b in bugs if b.status in ("open", "in_progress"))
    print(f"[connector] Total bugs: {len(bugs)} | Open/In-Progress: {open_cnt}")


def cmd_list(args: argparse.Namespace) -> None:
    vault_dir = _vault_dir()
    if args.pull:
        pull_vault(vault_dir, _vault_repo(), _vault_branch(), download_media=False)
    _, bugs = load_bugs(vault_dir)
    bugs.sort(key=lambda b: b.bug_id, reverse=True)

    flt = args.status
    if flt == "active":
        bugs = [b for b in bugs if b.status in ("open", "in_progress")]
    elif flt != "all":
        bugs = [b for b in bugs if b.status == flt]

    bugs = bugs[: args.limit]
    if not bugs:
        print(f"No bugs matching status='{flt}'.")
        return

    for b in bugs:
        st = STATUS_BADGES.get(b.status, b.status)
        snippet = b.text.strip().replace("\n", " ")
        if not snippet:
            tr = next((m.transcript.strip().replace("\n", " ") for m in b.media if m.transcript.strip()), "")
            snippet = f"[Speech] {tr}" if tr else f"({len(b.media)} media files)"
        if len(snippet) > 95:
            snippet = snippet[:92] + "..."
        print(f"#{b.bug_id:04d} | {st:14s} | {b.created_at_iso[:16]} | {b.author_name} | {media_summary_icons(b)} | {snippet}")


def cmd_show(args: argparse.Namespace) -> None:
    vault_dir = _vault_dir()
    repo = _vault_repo()
    branch = _vault_branch()
    if args.pull:
        pull_vault(vault_dir, repo, branch, download_media=False)
    _, bugs = load_bugs(vault_dir)
    bug = next((b for b in bugs if b.bug_id == args.bug_id), None)
    if not bug:
        print(f"Bug #{args.bug_id:04d} not found.", file=sys.stderr)
        sys.exit(1)

    # Ensure media for THIS bug is downloaded locally so AI can immediately read_file it!
    for m in bug.media:
        if m.downloaded and m.vault_rel_path:
            local_media = vault_dir / m.vault_rel_path
            if not local_media.exists():
                raw_m, _ = _gh_api_get_raw_bytes(repo, m.vault_rel_path, branch)
                if raw_m is not None:
                    local_media.parent.mkdir(parents=True, exist_ok=True)
                    local_media.write_bytes(raw_m)

    print(render_report_md(bug))
    if bug.media:
        print("=== LOCAL MEDIA PATHS (ready for AI read_file) ===")
        for idx, m in enumerate(bug.media, start=1):
            if m.downloaded and m.vault_rel_path:
                abs_path = (vault_dir / m.vault_rel_path).resolve()
                exists = "OK" if abs_path.exists() else "MISSING"
                print(f"  [{idx}] ({m.kind}, {exists}) {abs_path}")
            else:
                print(f"  [{idx}] ({m.kind}, SKIPPED: {m.skip_reason})")


def cmd_mark(args: argparse.Namespace) -> None:
    if args.status not in VALID_STATUSES:
        print(f"Invalid status '{args.status}'. Choose from: {', '.join(VALID_STATUSES)}", file=sys.stderr)
        sys.exit(1)

    vault_dir = _vault_dir()
    repo = _vault_repo()
    branch = _vault_branch()
    pull_vault(vault_dir, repo, branch, download_media=False)
    raw, bugs = load_bugs(vault_dir)
    bug = next((b for b in bugs if b.bug_id == args.bug_id), None)
    if not bug:
        print(f"Bug #{args.bug_id:04d} not found.", file=sys.stderr)
        sys.exit(1)

    bug.status = args.status
    if args.note:
        bug.resolution_note = args.note
    bug.updated_at_iso = utc_now_iso()
    bug.ensure_report_path()

    # Update local + push to private GitHub Vault via gh api
    report_bytes = render_report_md(bug).encode("utf-8")
    report_abs = vault_dir / bug.report_rel_path
    report_abs.parent.mkdir(parents=True, exist_ok=True)
    report_abs.write_bytes(report_bytes)

    raw["updated_at_iso"] = utc_now_iso()
    raw["bugs"] = [b.to_dict() for b in sorted(bugs, key=lambda x: x.bug_id)]
    state_bytes = json.dumps(raw, ensure_ascii=False, indent=2).encode("utf-8")
    (vault_dir / "bugs" / "state.json").write_bytes(state_bytes)

    index_bytes = render_index_md(bugs, []).encode("utf-8")
    (vault_dir / "bugs" / "INDEX.md").write_bytes(index_bytes)

    msg = f"bug #{bug.bug_id:04d}: mark {bug.status}"
    _gh_api_put_file(repo, bug.report_rel_path, branch, report_bytes, msg)
    _gh_api_put_file(repo, "bugs/state.json", branch, state_bytes, msg)
    _gh_api_put_file(repo, "bugs/INDEX.md", branch, index_bytes, msg)

    if args.notify:
        badge = STATUS_BADGES.get(bug.status, bug.status.upper())
        note_line = f"\n📝 {html.escape(args.note)}" if args.note else ""
        event = {
            "bug_id": bug.bug_id,
            "status": bug.status,
            "note": args.note or "",
            "chat_id": bug.chat_id,
            "thread_id": bug.thread_id,
            "reply_to_message_id": bug.message_ids[0] if bug.message_ids else None,
            "message": f"{badge} <b>Баг #{bug.bug_id:04d} обновлён!</b>{note_line}",
            "created_at_iso": utc_now_iso(),
        }
        outbox_rel = f"outbox/bug_{bug.bug_id:04d}_{os.getpid()}_{bug.status}.json"
        _gh_api_put_file(repo, outbox_rel, branch, json.dumps(event, ensure_ascii=False, indent=2).encode("utf-8"), f"outbox: notify bug #{bug.bug_id:04d}")

    print(f"[connector] Bug #{bug.bug_id:04d} marked '{bug.status}' and pushed to {repo}" + (" (+Telegram notify queued)" if args.notify else ""))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Antigravity Telegram Bug Vault Connector")
    sub = p.add_subparsers(dest="command", required=True)

    sp_pull = sub.add_parser("pull", help="Pull latest bugs & ALL media from private GitHub Vault")
    sp_pull.set_defaults(func=cmd_pull)

    sp_list = sub.add_parser("list", help="List captured tester bugs")
    sp_list.add_argument("--status", default="active", choices=["active", "open", "in_progress", "fixed", "wontfix", "all"])
    sp_list.add_argument("--limit", type=int, default=30)
    sp_list.add_argument("--no-pull", dest="pull", action="store_false", default=True)
    sp_list.set_defaults(func=cmd_list)

    sp_show = sub.add_parser("show", help="Show bug details and download/print local media paths")
    sp_show.add_argument("bug_id", type=int)
    sp_show.add_argument("--no-pull", dest="pull", action="store_false", default=True)
    sp_show.set_defaults(func=cmd_show)

    sp_mark = sub.add_parser("mark", help="Update bug status in Vault (and optionally notify Telegram chat)")
    sp_mark.add_argument("bug_id", type=int)
    sp_mark.add_argument("status", choices=list(VALID_STATUSES))
    sp_mark.add_argument("--note", default="", help="Fix summary or developer comment")
    sp_mark.add_argument("--notify", action="store_true", help="Send status reply to the Telegram testers chat via bot outbox")
    sp_mark.set_defaults(func=cmd_mark)

    return p


def main() -> None:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
