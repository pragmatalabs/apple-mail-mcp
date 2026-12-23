"""Local context database.

Email text lives only in ``bodies`` here. The records that may leave this Mac
are built field by field in ``cloud_message`` and ``cloud_fact``.
"""

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

FACT_KINDS = ("person", "project", "decision", "commitment", "preference", "summary", "note")
MAX_FACT_CHARS = 2000
MAX_BODY_CHARS = 100_000
# A fact that repeats this much of an email word for word is a copy, not a note.
MAX_QUOTE_CHARS = 200
# Records dated further ahead than this come from a wrong clock or are forged;
# accepting them would make them win every later merge.
MAX_CLOCK_SKEW = 86_400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
    key TEXT PRIMARY KEY, account TEXT, mailbox TEXT, subject TEXT,
    sender_name TEXT, sender TEXT, date TEXT, is_read INTEGER, updated REAL, device TEXT);
CREATE INDEX IF NOT EXISTS messages_date ON messages (date);
CREATE INDEX IF NOT EXISTS messages_sender ON messages (sender);
CREATE TABLE IF NOT EXISTS local_ids (
    account TEXT, mailbox TEXT, mail_id INTEGER, key TEXT,
    PRIMARY KEY (account, mailbox, mail_id));
CREATE INDEX IF NOT EXISTS local_ids_key ON local_ids (key);
CREATE TABLE IF NOT EXISTS bodies (key TEXT PRIMARY KEY, text TEXT);
CREATE TABLE IF NOT EXISTS facts (
    key TEXT PRIMARY KEY, kind TEXT, about TEXT, text TEXT, due TEXT, status TEXT,
    source TEXT, updated REAL, device TEXT);
CREATE TABLE IF NOT EXISTS tombstones (key TEXT PRIMARY KEY, updated REAL, device TEXT);
CREATE TABLE IF NOT EXISTS cursors (
    account TEXT, mailbox TEXT, state TEXT, PRIMARY KEY (account, mailbox));
"""

_MESSAGE_FIELDS = ("key", "account", "mailbox", "subject", "sender_name",
                   "sender", "date", "is_read", "updated", "device")
_FACT_FIELDS = ("key", "kind", "about", "text", "due", "status", "source", "updated", "device")

_KEY = re.compile(r"[0-9a-f]{32}")
_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def context_dir() -> str:
    return os.path.expanduser("~/Library/Application Support/apple-mail-mcp/context")


def message_key(sender: str, date: str, subject: str) -> str:
    """Same email, same key on every Mac (Mail's own ids differ per Mac).

    The Message-ID header would be exact, but Mail needs about 0.7 s to read
    it, against 0.02 s for every other field.
    """
    basis = "\n".join((sender, date, subject))
    return hashlib.sha256(basis.encode("utf-8", "replace")).hexdigest()[:32]


def valid_day(value: str) -> bool:
    try:
        time.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return bool(_DAY.fullmatch(value))


def like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def cloud_message(row: sqlite3.Row) -> Dict[str, Any]:
    return {name: row[name] for name in _MESSAGE_FIELDS}


def cloud_fact(row: sqlite3.Row) -> Dict[str, Any]:
    return {name: row[name] for name in _FACT_FIELDS}


def _text(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or len(value) > limit:
        return False
    try:
        value.encode("utf-8")  # half of a surrogate pair cannot be stored
    except UnicodeEncodeError:
        return False
    return True


def _valid_stamp(record: Dict[str, Any]) -> bool:
    updated = record.get("updated")
    return (
        isinstance(updated, (int, float)) and not isinstance(updated, bool)
        and 0 < updated < time.time() + MAX_CLOCK_SKEW
        and isinstance(record.get("key"), str) and bool(_KEY.fullmatch(record["key"]))
        and isinstance(record.get("device"), str) and bool(_KEY.fullmatch(record["device"]))
    )


def _valid_message(r: Dict[str, Any]) -> bool:
    return (
        _valid_stamp(r)
        and all(_text(r.get(n), 2000) for n in
                ("account", "mailbox", "subject", "sender_name", "sender"))
        and isinstance(r.get("date"), str) and bool(_DATE.fullmatch(r["date"]))
        and r.get("is_read") in (0, 1)
    )


def _valid_fact(r: Dict[str, Any]) -> bool:
    return (
        _valid_stamp(r)
        and r.get("kind") in FACT_KINDS
        and _text(r.get("about"), 200) and _text(r.get("text"), MAX_FACT_CHARS)
        and (r.get("due") == "" or (_text(r.get("due"), 10) and valid_day(r["due"])))
        and r.get("status") in ("open", "done")
        and (r.get("source") == "" or (_text(r.get("source"), 32) and bool(_KEY.fullmatch(r["source"]))))
    )


class Store:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    # --- settings ---------------------------------------------------------
    def get(self, name: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, name: str, value: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (name, json.dumps(value)))

    @property
    def device(self) -> str:
        device = self.get("device")
        if not device:
            device = uuid.uuid4().hex
            self.set("device", device)
        return device

    # --- merge ------------------------------------------------------------
    def _forgotten(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM tombstones WHERE key = ?", (key,)).fetchone() is not None

    def _merge(self, table: str, fields: tuple, record: Dict[str, Any]) -> bool:
        """Insert unless forgotten; the newest version of a record wins."""
        if self._forgotten(record["key"]):
            return False
        old = self.db.execute(
            f"SELECT updated, device FROM {table} WHERE key = ?", (record["key"],)).fetchone()
        if old and (old["updated"], old["device"]) >= (record["updated"], record["device"]):
            return False
        marks = ", ".join("?" * len(fields))
        self.db.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(fields)}) VALUES ({marks})",
                        [record[name] for name in fields])
        return True

    def merge_message(self, record: Dict[str, Any]) -> Optional[bool]:
        """True: stored, False: nothing new, None: invalid."""
        if not _valid_message(record):
            return None
        return self._merge("messages", _MESSAGE_FIELDS, record)

    def merge_fact(self, record: Dict[str, Any]) -> Optional[bool]:
        if not _valid_fact(record):
            return None
        if record["source"] and self._forgotten(record["source"]):
            return False
        return self._merge("facts", _FACT_FIELDS, record)

    def merge_tombstone(self, record: Dict[str, Any]) -> Optional[bool]:
        if not _valid_stamp(record):
            return None
        if self._forgotten(record["key"]):
            return False
        self._forget(record["key"], record["updated"], record["device"])
        return True

    # --- writes from this Mac ---------------------------------------------
    def add_message(self, *, account: str, mailbox: str, subject: str,
                    sender_name: str, sender: str, date: str, is_read: bool, mail_id: int) -> bool:
        """Store an email's details. Returns True when new or changed."""
        key = message_key(sender, date, subject)
        # Also for forgotten emails, so they are not read again every time.
        self.db.execute("INSERT OR REPLACE INTO local_ids VALUES (?, ?, ?, ?)",
                        (account, mailbox, mail_id, key))
        if self._forgotten(key):
            return False
        values = {
            "key": key, "account": account[:2000],
            "mailbox": mailbox[:2000], "subject": subject[:2000],
            "sender_name": sender_name[:2000], "sender": sender[:2000], "date": date,
            "is_read": int(is_read), "updated": time.time(), "device": self.device,
        }
        old = self.db.execute("SELECT * FROM messages WHERE key = ?", (key,)).fetchone()
        # Unchanged emails keep their stamp, so their cloud file is not rewritten.
        if old and all(old[n] == values[n] for n in _MESSAGE_FIELDS if n not in ("updated", "device")):
            return False
        return bool(self.merge_message(values))

    def skip_mail_id(self, account: str, mailbox: str, mail_id: int) -> None:
        """Do not try an unreadable email again."""
        self.db.execute("INSERT OR REPLACE INTO local_ids VALUES (?, ?, ?, '')",
                        (account, mailbox, mail_id))

    def add_body(self, key: str, text: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO bodies VALUES (?, ?)", (key, text[:MAX_BODY_CHARS]))

    def copies_email(self, text: str) -> bool:
        """Whether text repeats a long passage of an email kept on this Mac."""
        wanted = " ".join(text.split())
        if len(wanted) < MAX_QUOTE_CHARS:
            return False
        half = MAX_QUOTE_CHARS // 2
        # Any passage of MAX_QUOTE_CHARS contains one of these whole pieces.
        pieces = [wanted[i:i + half] for i in range(0, len(wanted) - half + 1, half)]
        for row in self.db.execute("SELECT text FROM bodies"):
            body = " ".join(row["text"].split())
            if any(piece in body for piece in pieces):
                return True
        return False

    def add_fact(self, kind: str, about: str, text: str, due: str, source: str) -> str:
        key = uuid.uuid4().hex
        saved = self.merge_fact({"key": key, "kind": kind, "about": about, "text": text, "due": due,
                         "status": "open", "source": source, "updated": time.time(),
                         "device": self.device})
        if not saved:
            raise ValueError("The fact contains text that cannot be saved.")
        return key

    def finish_fact(self, key: str) -> bool:
        done = self.db.execute(
            "UPDATE facts SET status = 'done', updated = ?, device = ? WHERE key = ?",
            (time.time(), self.device, key))
        return done.rowcount > 0

    def _forget(self, key: str, updated: float, device: str) -> None:
        # Only the key is kept, so other Macs delete their copy too.
        for row in self.db.execute("SELECT key FROM facts WHERE source = ?", (key,)).fetchall():
            self._forget(row["key"], updated, device)
        for table in ("messages", "facts", "bodies"):
            self.db.execute(f"DELETE FROM {table} WHERE key = ?", (key,))
        self.db.execute("INSERT OR REPLACE INTO tombstones VALUES (?, ?, ?)", (key, updated, device))

    def forget(self, keys: List[str]) -> int:
        now, device = time.time(), self.device
        for key in keys:
            self._forget(key, now, device)
        return len(keys)


@contextmanager
def open_store() -> Iterator[Store]:
    """Open the database; commits on success, rolls back on error."""
    folder = context_dir()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    path = os.path.join(folder, "context.db")
    os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    os.chmod(path, 0o600)
    db = sqlite3.connect(path, timeout=30)
    try:
        db.row_factory = sqlite3.Row
        # Overwrite deleted content instead of leaving it in free pages.
        db.execute("PRAGMA secure_delete = ON")
        db.executescript(_SCHEMA)
        with db:
            yield Store(db)
    finally:
        db.close()
