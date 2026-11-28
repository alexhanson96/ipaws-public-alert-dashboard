

def run_supabase_write_test():
    """Upsert two unmistakable synthetic rows, then upsert them again.

    The second pass deliberately exercises the conflict/update path using
    the same CAP identifiers. These rows are not FEMA alerts and are only
    intended for a private test deployment.
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    active_expires = (now + timedelta(minutes=35)).isoformat()
    archive_issued = now - timedelta(hours=2)
    archive_expires = now - timedelta(hours=1)

    common = {
        "sender": "internal-test",
        "source": "INTERNAL TEST - NOT A FEMA ALERT",
        "event": "SUPABASE DATABASE WRITE TEST",
        "event_code": "TEST",
        "alert_type": "OTHER",
        "description": (
            "Synthetic record used only to verify Supabase insert and update "
            "permissions. This is not an actual emergency alert."
        ),
        "instruction": "No action is required. This is a test record.",
        "state": "TEST ONLY",
        "state_code": "",
        "county": "TEST RECORD - NOT A REAL LOCATION",
        "county_code": "",
        "area_description": "TEST RECORD - NOT A REAL LOCATION",
        "geocode": {"test_record": True},
        "polygon": [],
        "circle": [],
        "raw_cap": {"test_record": True, "not_a_fema_alert": True},
        "updated_at": now_iso,
    }

    test_records = [
        {
            **common,
            "cap_identifier": "INTERNAL-SUPABASE-WRITE-TEST-ACTIVE",
            "headline": "TEST ONLY - Supabase active-record write check",
            "issued_at": now_iso,
            "effective_at": now_iso,
            "expires_at": active_expires,
            "status": "active",
        },
        {
            **common,
            "cap_identifier": "INTERNAL-SUPABASE-WRITE-TEST-ARCHIVE",
            "headline": "TEST ONLY - Supabase archived-record write check",
            "issued_at": archive_issued.isoformat(),
            "effective_at": archive_issued.isoformat(),
            "expires_at": archive_expires.isoformat(),
            "status": "expired",
        },
    ]

    log.warning(
        "SUPABASE WRITE TEST ENABLED: sending 2 clearly labeled synthetic "
        "records. These are NOT FEMA alerts."
    )
    first_pass = supabase_upsert(test_records)
    log.info(
        "Supabase test first pass succeeded: %d test row(s) inserted or upserted.",
        first_pass,
    )

    # Same CAP identifiers again: this confirms the upsert/update path.
    second_pass = supabase_upsert(test_records)
    log.info(
        "Supabase test second pass succeeded: %d test row(s) upserted again; "
        "insert/update permissions appear functional.",
        second_pass,
    )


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

    if SUPABASE_WRITE_TEST_ENABLED:
        run_supabase_write_test()

    log.info(
        "Publisher run complete: %d unique FEMA alert(s) upserted.",
        published,
    )


if __name__ == "__main__":
    main()
