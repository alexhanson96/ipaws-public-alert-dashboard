            successes += 1
        except Exception:
            failures += 1
            log.exception("FEMA %s feed retrieval failed.", feed_name)

    if successes == 0:
        raise RuntimeError("All enabled FEMA feeds failed; nothing was published.")

    # Merge duplicate CAP identifiers found in both FEMA feeds.
    combined = {}
    for record in collected:
        cap_id = record["cap_identifier"]
        if cap_id not in combined:
            combined[cap_id] = record
            continue

        existing = combined[cap_id]
        source_names = list(dict.fromkeys(
            [part.strip() for part in
             (existing["source"] + ", " + record["source"]).split(",")]
        ))
        existing["source"] = ", ".join(source_names)

        # Prefer the record with more complete CAP content/geography.
        if (
            len(json.dumps(record.get("raw_cap", {})))
            > len(json.dumps(existing.get("raw_cap", {})))
        ):
            record["source"] = existing["source"]
            combined[cap_id] = record

    log.info(
        "FEMA collection complete: %d retrieved record(s), %d unique "
        "CAP identifier(s), %d feed failure(s).",
        len(collected), len(combined), failures,
    )
    return list(combined.values())


# ---------------------------------------------------------------------
# Supabase publishing
# ---------------------------------------------------------------------

def supabase_upsert(records):
    if not records:
        log.info("No new FEMA records in the requested lookback window.")
        return 0

    endpoint = (
        f"{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}"
        "?on_conflict=cap_identifier"
    )

    headers = {
        "apikey": SUPABASE_SECRET_KEY,
        "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
        "User-Agent": USER_AGENT,
    }

    total = 0
    for start in range(0, len(records), UPSERT_BATCH_SIZE):
        batch = records[start:start + UPSERT_BATCH_SIZE]
        body = json.dumps(batch, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers=headers,
            method="POST",
        )

        try:
            with urllib.request.urlopen(
                request, timeout=REQUEST_TIMEOUT
            ) as response:
                if response.status not in (200, 201, 204):
                    raise RuntimeError(
                        f"Supabase returned unexpected HTTP {response.status}."
                    )
            total += len(batch)
            log.info(
                "Published/upserted batch of %d alert(s) to Supabase.",
                len(batch),
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Supabase upsert failed (HTTP {exc.code}): {detail}"
            ) from exc

    return total


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------

def main():
    if not SUPABASE_URL:
        raise SystemExit("Missing required environment variable SUPABASE_URL.")
    if not SUPABASE_SECRET_KEY:
        raise SystemExit(
            "Missing required environment variable SUPABASE_SECRET_KEY."
        )
    if not SUPABASE_URL.startswith("https://"):
        raise SystemExit("SUPABASE_URL must begin with https://.")
    if FEMA_EAS_LOOKBACK_MINUTES < 1 or FEMA_WEA_LOOKBACK_MINUTES < 1:
        raise SystemExit("FEMA lookback settings must be at least 1 minute.")

    log.info(
        "Starting FEMA-only public alert publisher. "
        "FEMA EAS=%s (lookback=%d min); FEMA WEA=%s (lookback=%d min). "
        "GlobalEAS is not contacted. Email delivery is not performed.",
        "enabled" if FEMA_EAS_ENABLED else "disabled",
        FEMA_EAS_LOOKBACK_MINUTES,
        "enabled" if FEMA_WEA_ENABLED else "disabled",
        FEMA_WEA_LOOKBACK_MINUTES,
    )

    records = fetch_all_fema_alerts()
    published = supabase_upsert(records)

    log.info(
        "Publisher run complete: %d unique FEMA alert(s) upserted.",
        published,
    )
