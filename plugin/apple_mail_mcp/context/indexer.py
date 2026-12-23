"""Read email details from Mail in small batches that can be resumed.

Mail loads the whole mailbox again for every message read by position
(``message 5 of mailbox``): about 0.7 s each with 300,000 emails. Asking once
for the id of every message takes seconds, and reading a message by id is
fast. That list is newest first; the ids themselves do not follow dates.
"""

import json
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Any, Dict, List, Optional, Tuple

from apple_mail_mcp.context.store import Store
from apple_mail_mcp.core import (
    build_mailbox_ref,
    escape_applescript,
    run_applescript,
    sanitize_field_script,
)

MAX_BATCH = 500
SCAN_SECONDS = 20
LIST_SECONDS = 45
# A few emails may be out of order, so one old email does not end the scan.
OLD_IN_A_ROW = 20
BODY_SECONDS = 5
MAX_BODY_READS = 10

_LINE = re.compile(r"(\d+)\|\|\|(\d+)-(\d+)-(\d+)-(\d+)\|\|\|(true|false)\|\|\|(.*?)\|\|\|(.*)")


def _mailbox_script(account: str, mailbox: str, body: str) -> str:
    return f'''
    tell application "Mail"
        set targetAccount to account "{escape_applescript(account)}"
        {build_mailbox_ref(mailbox)}
        {body}
    end tell
    '''


def list_ids(account: str, mailbox: str) -> List[int]:
    """Mail's ids for the whole mailbox, newest email first."""
    output = run_applescript(_mailbox_script(account, mailbox, '''
        set allIds to id of every message of targetMailbox
        set AppleScript's text item delimiters to ","
        set outputText to allIds as string
        set AppleScript's text item delimiters to ""
        return outputText'''), timeout=LIST_SECONDS)
    ids = [part.strip() for part in output.split(",") if part.strip()]
    if not all(part.isdigit() for part in ids):
        raise RuntimeError("Mail did not return message ids")
    return [int(part) for part in ids]


def _read(account: str, mailbox: str, ids: List[int]) -> Tuple[List[Dict[str, Any]], List[int]]:
    """Read these emails in order. Returns (emails, unreadable ids).

    Stops early when Mail is slow; ids in neither list were not reached.
    """
    output = run_applescript(_mailbox_script(account, mailbox, f'''
        set outputLines to {{}}
        set startedAt to current date
        repeat with candidateRef in {{{", ".join(map(str, ids))}}}
            if ((current date) - startedAt) > {SCAN_SECONDS} then exit repeat
            set candidateId to candidateRef as integer
            try
                set aMessage to «class mssg» id candidateId of targetMailbox
                set {{messageSubject, messageSender, d, isRead}} to {{subject, sender, date received, read status}} of aMessage
                if messageSubject is missing value then set messageSubject to ""
                if messageSender is missing value then set messageSender to ""
                {sanitize_field_script("messageSubject", "messageSender")}
                set dateText to ((year of d) as string) & "-" & ((month of d) as integer) & "-" & (day of d) & "-" & (time of d)
                set end of outputLines to (candidateId as string) & "|||" & dateText & "|||" & isRead & "|||" & messageSender & "|||" & messageSubject
            on error number errorNumber
                -- A timeout is Mail being busy, not an unreadable email.
                if errorNumber is -1712 then exit repeat
                set end of outputLines to "BAD " & (candidateId as string)
            end try
        end repeat
        set AppleScript's text item delimiters to linefeed
        set outputText to outputLines as string
        set AppleScript's text item delimiters to ""
        return outputText'''), timeout=SCAN_SECONDS + 25)

    emails, bad = [], []
    # Not splitlines(): it also splits on characters a subject may contain,
    # which would let a sender forge rows.
    for line in output.split("\n"):
        if line.startswith("BAD ") and line[4:].isdigit():
            bad.append(int(line[4:]))
            continue
        match = _LINE.fullmatch(line)
        if not match:
            continue
        mail_id, year, month, day, seconds, is_read, sender, subject = match.groups()
        try:
            local = datetime(int(year), int(month), int(day)) + timedelta(seconds=int(seconds))
            date = local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OverflowError, OSError):
            bad.append(int(mail_id))
            continue
        name, address = parseaddr(sender)
        emails.append({
            "mail_id": int(mail_id), "date": date,
            "is_read": is_read == "true", "subject": subject,
            "sender_name": name, "sender": (address or sender).lower(),
        })
    return emails, bad


def index_batch(store: Store, account: str, mailbox: str, days_back: int, batch_size: int) -> Dict[str, Any]:
    """Index the newest emails not indexed yet, back to days_back."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    known = {row["mail_id"] for row in store.db.execute(
        "SELECT mail_id FROM local_ids WHERE account = ? AND mailbox = ?", (account, mailbox))}
    unknown = [i for i in list_ids(account, mailbox) if i not in known]
    # The extra emails let a small batch still see that the period has ended.
    wanted = unknown[:batch_size + OLD_IN_A_ROW]
    emails, bad = _read(account, mailbox, wanted) if wanted else ([], [])

    read = added = old = 0
    for email in emails:
        if email["date"] < cutoff:
            old += 1
            if old >= OLD_IN_A_ROW:
                break
            continue
        old = 0
        read += 1
        added += store.add_message(account=account, mailbox=mailbox, **email)
    for mail_id in bad:
        store.skip_mail_id(account, mailbox, mail_id)
    everything_read = len(emails) + len(bad) >= len(unknown)
    complete = old >= OLD_IN_A_ROW or everything_read
    store.db.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?, ?)",
                     (account, mailbox, json.dumps({"complete": complete, "days_back": days_back})))
    result = {"read": read, "new_or_changed": added, "complete": complete}
    if bad:
        result["unreadable"] = len(bad)
    return result


def read_bodies(store: Store, account: str, mailbox: str, limit: int) -> Dict[str, int]:
    """Read text for the newest emails that have none. It stays on this Mac."""
    rows = store.db.execute(
        "SELECT l.key, MAX(l.mail_id) AS mail_id FROM local_ids l JOIN messages m ON m.key = l.key "
        "LEFT JOIN bodies b ON b.key = l.key WHERE b.key IS NULL AND l.account = ? "
        "AND l.mailbox = ? GROUP BY l.key ORDER BY m.date DESC LIMIT ?",
        (account, mailbox, min(limit, MAX_BODY_READS))).fetchall()
    read = failed = 0
    started = time.monotonic()
    for row in rows:
        # Text that is not downloaded can stall Mail, so give up early.
        if failed >= 2 or time.monotonic() - started > SCAN_SECONDS:
            break
        text: Optional[str] = None
        try:
            text = run_applescript(_mailbox_script(account, mailbox, f'''
        with timeout of {BODY_SECONDS} seconds
            return "OK" & (content of («class mssg» id {int(row["mail_id"])} of targetMailbox))
        end timeout'''), timeout=BODY_SECONDS + 5)
        except TimeoutError:
            raise
        except Exception:
            pass
        if text is None or not text.startswith("OK"):
            failed += 1
            continue
        store.add_body(row["key"], text[2:])
        read += 1
    return {"text_read": read, "text_failed": failed}
