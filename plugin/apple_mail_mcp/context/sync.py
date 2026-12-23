"""Copy the context to iCloud Drive and Google Drive, and merge other Macs' data.

The database itself never goes in a synced folder, where a half-synced write
would corrupt it. Each Mac writes a full plain-text snapshot into its own
folder and only reads the others:

    <cloud>/MailContext/devices/<device>/messages-2026-12.jsonl
                                         facts.jsonl
                                         tombstones.jsonl

Files from other Macs are treated as untrusted input and validated per record.
"""

import json
import os
import re
import stat
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from apple_mail_mcp.context.store import Store, cloud_fact, cloud_message

FOLDER = "MailContext"
MAX_FILE_BYTES = 200 * 1024 * 1024
_DEVICE = re.compile(r"[0-9a-f]{32}")
_FILE = re.compile(r"(messages-\d{4}-\d\d|facts|tombstones)\.jsonl")
_DRIVE_ROOTS = ("My Drive", "Mi unidad")


def icloud_root() -> Optional[str]:
    path = os.path.expanduser("~/Library/Mobile Documents/com~apple~CloudDocs")
    return path if os.path.isdir(path) else None


def google_drive_roots() -> Dict[str, str]:
    """Google Drive for desktop accounts on this Mac: name -> folder."""
    base = os.path.expanduser("~/Library/CloudStorage")
    found = {}
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return {}
    for name in names:
        if not name.startswith("GoogleDrive-"):
            continue
        for root in _DRIVE_ROOTS:
            path = os.path.join(base, name, root)
            if os.path.isdir(path):
                found[name.removeprefix("GoogleDrive-")] = path
                break
    return found


def configured_roots(store: Store) -> Dict[str, Optional[str]]:
    """Cloud name -> folder, or None when it is turned on but unavailable."""
    clouds = store.get("clouds", {})
    roots: Dict[str, Optional[str]] = {}
    if clouds.get("icloud"):
        roots["icloud"] = icloud_root()
    if clouds.get("google_drive"):
        roots["google_drive"] = google_drive_roots().get(clouds["google_drive"])
    return roots


def _devices_dir(root: str, create: bool) -> str:
    path = os.path.join(root, FOLDER, "devices")
    if create:
        os.makedirs(path, mode=0o700, exist_ok=True)
    # A link here could send the snapshot to a folder shared with others.
    expected = os.path.join(os.path.realpath(root), FOLDER, "devices")
    if os.path.realpath(path) != expected:
        raise OSError(f"{FOLDER} is a link to another place")
    return path


def _snapshot(store: Store) -> Dict[str, bytes]:
    """This Mac's files: name -> content. The only data that leaves the Mac."""
    lines: Dict[str, List[str]] = {"facts.jsonl": [], "tombstones.jsonl": []}

    def add(name: str, record: Dict[str, Any]) -> None:
        lines.setdefault(name, []).append(json.dumps(record, ensure_ascii=False, sort_keys=True))

    for row in store.db.execute("SELECT * FROM messages ORDER BY key"):
        add(f"messages-{row['date'][:7]}.jsonl", cloud_message(row))
    for row in store.db.execute("SELECT * FROM facts ORDER BY key"):
        add("facts.jsonl", cloud_fact(row))
    for row in store.db.execute("SELECT key, updated, device FROM tombstones ORDER BY key"):
        add("tombstones.jsonl", dict(row))
    return {name: "".join(line + "\n" for line in found).encode("utf-8")
            for name, found in lines.items()}


def _write(folder: str, name: str, content: bytes) -> bool:
    path = os.path.join(folder, name)
    try:
        with open(path, "rb") as current:
            if current.read() == content:
                return False
    except FileNotFoundError:
        pass
    # Replace in one step, so a sync client never uploads half a file.
    fd, temp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(content)
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise
    return True


def _export(root: str, device: str, files: Dict[str, bytes]) -> int:
    folder = os.path.join(_devices_dir(root, create=True), device)
    if os.path.islink(folder):
        raise OSError("this Mac's folder is a link to another place")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    written = sum(_write(folder, name, content) for name, content in files.items())
    for name in os.listdir(folder):
        if _FILE.fullmatch(name) and name not in files:
            os.unlink(os.path.join(folder, name))
            written += 1
    return written


def _read_lines(path: str) -> Tuple[List[Dict[str, Any]], int]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            raise OSError("not a normal file, or too large")
        content = source.read()
    records, bad = [], 0
    for line in content.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            record = None
        if isinstance(record, dict):
            records.append(record)
        else:
            bad += 1
    return records, bad


def _import(store: Store, cloud: str, root: str, seen: Dict[str, Any]) -> Dict[str, int]:
    result = {"received": 0, "rejected": 0, "unreadable_files": 0}
    devices = _devices_dir(root, create=False)
    if not os.path.isdir(devices):
        return result
    found = []
    for device in sorted(os.listdir(devices)):
        folder = os.path.join(devices, device)
        if device == store.device or not _DEVICE.fullmatch(device) or os.path.islink(folder):
            continue
        if os.path.isdir(folder):
            found += [(device, name) for name in os.listdir(folder) if _FILE.fullmatch(name)]
    # Deletions first, so forgotten data is never stored again.
    for device, name in sorted(found, key=lambda item: (item[1] != "tombstones.jsonl", item)):
        path = os.path.join(devices, device, name)
        try:
            info = os.lstat(path)
            mark = [info.st_mtime_ns, info.st_size]
            label = f"{cloud}/{device}/{name}"
            if seen.get(label) == mark:
                continue
            records, bad = _read_lines(path)
        except OSError:
            result["unreadable_files"] += 1
            continue
        merge = (store.merge_tombstone if name == "tombstones.jsonl"
                 else store.merge_fact if name == "facts.jsonl" else store.merge_message)
        for record in records:
            outcome = merge(record)
            if outcome is None:
                bad += 1
            result["received"] += outcome is True
        result["rejected"] += bad
        if not bad:
            seen[label] = mark
    return result


def sync(store: Store) -> Dict[str, Any]:
    """Merge every cloud, then write this Mac's snapshot to every cloud."""
    roots = configured_roots(store)
    report: Dict[str, Any] = {}
    seen = store.get("seen_files", {})
    for cloud, root in roots.items():
        if root is None:
            report[cloud] = {"ok": False, "error": "folder not found on this Mac"}
            continue
        try:
            report[cloud] = {"ok": True, **_import(store, cloud, root, seen)}
        except OSError as exc:
            report[cloud] = {"ok": False, "error": str(exc)}
    store.set("seen_files", seen)

    files = _snapshot(store)
    for cloud, root in roots.items():
        if root is None or not report[cloud]["ok"]:
            continue
        try:
            report[cloud]["files_written"] = _export(root, store.device, files)
        except OSError as exc:
            report[cloud].update(ok=False, error=str(exc))
    return report
