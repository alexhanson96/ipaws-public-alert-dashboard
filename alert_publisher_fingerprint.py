"""Shared, lightweight change detection for the IPAWS/NWS publishers.

Requires the nullable public.alerts.publisher_fingerprint text column.
A missing fingerprint is initialized on the next normal publisher pass;
there is deliberately no historical backfill.
"""

from __future__ import annotations

import hashlib
import json
from urllib.parse import urlencode

FINGERPRINT_VERSION = "v1:"
# These values are database bookkeeping, not source content. Status is
# checked separately because CAP reference reconciliation can change it.
IGNORED_FIELDS = {"id", "created_at", "updated_at", "publisher_fingerprint", "status"}
LOOKUP_SELECT = "cap_identifier,source,status,publisher_fingerprint"
MAX_LOOKUP_URL_LENGTH = 1500
MAX_LOOKUP_IDENTIFIERS = 40
TERMINAL_STATUSES = {"cancelled", "updated"}


class LookupURLTooLong(RuntimeError):
    """A gateway rejected a lookup URL; try smaller batches."""


def publisher_fingerprint(record: dict) -> str:
    """Stable content hash, insensitive to JSON object key order/run timestamps."""
    content = {key: value for key, value in record.items() if key not in IGNORED_FIELDS}
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return FINGERPRINT_VERSION + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def lookup_params(identifiers: list[str]) -> dict[str, str]:
    # CAP identifiers are arbitrary strings, including punctuation that has
    # meaning in PostgREST filters. Quote each value and escape its contents.
    quoted = ['"' + identifier.replace('\\', '\\\\').replace('"', '\\"') + '"' for identifier in identifiers]
    return {
        "select": LOOKUP_SELECT,
        "cap_identifier": "in.(" + ",".join(quoted) + ")",
        "limit": str(len(identifiers)),
    }


def lookup_batches(endpoint: str, identifiers: list[str]):
    """Pack short IDs efficiently without exceeding a conservative URL limit."""
    batch: list[str] = []
    for identifier in dict.fromkeys(identifiers):
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("Missing or invalid CAP identifier in publisher lookup.")
        candidate = batch + [identifier]
        url_length = len(endpoint) + 1 + len(urlencode(lookup_params(candidate)))
        if batch and (len(candidate) > MAX_LOOKUP_IDENTIFIERS or url_length > MAX_LOOKUP_URL_LENGTH):
            yield batch
            batch = [identifier]
        else:
            batch = candidate
    if batch:
        yield batch


def lookup_existing_records(endpoint: str, identifiers: list[str], fetch_rows) -> dict[str, dict]:
    """Read only IDs, source, status and hashes, never full CAP bodies."""
    existing: dict[str, dict] = {}

    def read(batch: list[str]):
        try:
            rows = fetch_rows(lookup_params(batch))
        except LookupURLTooLong:
            if len(batch) == 1:
                raise
            middle = len(batch) // 2
            read(batch[:middle])
            read(batch[middle:])
            return
        if not isinstance(rows, list):
            raise RuntimeError("Unexpected Supabase fingerprint lookup response.")
        requested = set(batch)
        for row in rows:
            if (
                not isinstance(row, dict)
                or row.get("cap_identifier") not in requested
                or any(key not in row for key in ("source", "status", "publisher_fingerprint"))
            ):
                raise RuntimeError("Invalid row returned by Supabase fingerprint lookup.")
            existing[row["cap_identifier"]] = row

    for batch in lookup_batches(endpoint, identifiers):
        read(batch)
    return existing


def prepare_publishable(records: list[dict], existing: dict[str, dict], *, preserve_fema: bool = False):
    """Return new/changed copies plus skip counts, leaving incoming records intact.

    CAP reference reconciliation can mark an earlier alert cancelled or
    superseded. Seeing that same original in a later lookback must never
    reactivate it. Explicit incoming cancellation still takes precedence.
    """
    changed = []
    unchanged = 0
    skipped_fema = 0
    for record in records:
        previous = existing.get(record["cap_identifier"])
        if previous and preserve_fema and "FEMA" in str(previous.get("source") or "").upper():
            skipped_fema += 1
            continue

        fingerprint = publisher_fingerprint(record)
        target_status = record.get("status")
        previous_status = previous.get("status") if previous else None
        if previous_status in TERMINAL_STATUSES and target_status in {"active", "expired"}:
            target_status = previous_status

        if previous and previous.get("publisher_fingerprint") == fingerprint and previous_status == target_status:
            unchanged += 1
            continue

        changed.append({**record, "status": target_status, "publisher_fingerprint": fingerprint})
    return changed, unchanged, skipped_fema
