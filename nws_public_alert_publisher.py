#!/usr/bin/env python3
"""
NWS public alert publisher for the IPAWS Alert Monitoring Service.

Fetches the National Weather Service's seven-day alerts collection and
publishes NWS alerts to the existing Supabase public.alerts table.

This is intentionally separate from fema_public_alert_publisher.py.
It does not contact GlobalEAS and does not send email.

Required environment variables:
    SUPABASE_URL
    SUPABASE_SECRET_KEY

Optional environment variables:
    REQUEST_TIMEOUT       (default: 30)
    LOG_LEVEL             (default: INFO)
    NWS_USER_AGENT        (default: IPAWS Alert Monitoring Service + website URL)
    NWS_MAX_PAGES         (default: 20; 500 alerts per page)
    NWS_LOOKBACK_MINUTES  (default: 25; only fetch alerts issued since this time)

The NWS API's /alerts endpoint is restricted to a recent sent-time window
(default 25 minutes). The script does not delete old Supabase rows, so
previously ingested alerts remain available in the site's historical archive.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from typing import Any
from urllib.parse import urlparse

import requests


NWS_ALERTS_URL = "https://api.weather.gov/alerts"
NWS_API_HOST = "api.weather.gov"
SUPABASE_TABLE = "alerts"
PAGE_SIZE = 500
UPSERT_BATCH_SIZE = 100
EXISTING_LOOKUP_BATCH_SIZE = 5

STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
    "AS": "American Samoa", "GU": "Guam", "MP": "Northern Mariana Islands",
    "PR": "Puerto Rico", "VI": "U.S. Virgin Islands",
}

STATE_FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06",
    "CO": "08", "CT": "09", "DE": "10", "DC": "11", "FL": "12",
    "GA": "13", "HI": "15", "ID": "16", "IL": "17", "IN": "18",
    "IA": "19", "KS": "20", "KY": "21", "LA": "22", "ME": "23",
    "MD": "24", "MA": "25", "MI": "26", "MN": "27", "MS": "28",
    "MO": "29", "MT": "30", "NE": "31", "NV": "32", "NH": "33",
    "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38",
    "OH": "39", "OK": "40", "OR": "41", "PA": "42", "RI": "44",
    "SC": "45", "SD": "46", "TN": "47", "TX": "48", "UT": "49",
    "VT": "50", "VA": "51", "WA": "53", "WV": "54", "WI": "55",
    "WY": "56", "AS": "60", "GU": "66", "MP": "69", "PR": "72",
    "VI": "78",
}

UGC_RE = re.compile(r"^([A-Z]{2})[CZ](\d{3}|ALL|000)$")


def configure_logging() -> None:
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s: %(message)s",
    )


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def parse_datetime(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def iso_or_none(value: Any) -> str | None:
    parsed = parse_datetime(value)
    return parsed.isoformat() if parsed else None


def text_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return str(value)


def unique(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def extract_state_and_county_codes(geocode: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return state abbreviations and five-digit state+county FIPS codes."""
    states: list[str] = []
    counties: list[str] = []

    ugc_values = geocode.get("UGC") or []
    if isinstance(ugc_values, str):
        ugc_values = [ugc_values]

    for raw_code in ugc_values:
        code = str(raw_code).strip().upper()
        match = UGC_RE.match(code)
        if match:
            state_abbr, suffix = match.groups()
            if state_abbr in STATE_NAMES:
                states.append(state_abbr)
            # Only county UGCs (C) identify counties. Zone UGCs do not.
            if code[2:3] == "C" and suffix.isdigit() and suffix not in {"000"}:
                state_fips = STATE_FIPS.get(state_abbr)
                if state_fips:
                    counties.append(state_fips + suffix)

    same_values = geocode.get("SAME") or []
    if isinstance(same_values, str):
        same_values = [same_values]

    for raw_code in same_values:
        code = str(raw_code).strip()
        # NWS SAME is normally 0 + 2-digit state FIPS + 3-digit county FIPS.
        if len(code) == 6 and code.isdigit() and code.startswith("0"):
            fips5 = code[1:]
            state_fips = fips5[:2]
            state_abbr = next(
                (abbr for abbr, fips in STATE_FIPS.items() if fips == state_fips),
                None,
            )
            if state_abbr:
                states.append(state_abbr)
                if fips5[2:] != "000":
                    counties.append(fips5)

    return unique(states), unique(counties)


def geojson_to_cap_polygons(geometry: Any) -> list[str]:
    """
    Convert GeoJSON Polygon/MultiPolygon outer rings to the table's
    CAP-style strings: 'latitude,longitude latitude,longitude ...'.
    """
    if not isinstance(geometry, dict):
        return []

    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list):
        return []

    polygons: list[list[Any]] = []
    if geometry_type == "Polygon":
        polygons = [coordinates]
    elif geometry_type == "MultiPolygon":
        polygons = coordinates
    else:
        return []

    converted: list[str] = []
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            continue
        outer_ring = polygon[0]
        if not isinstance(outer_ring, list):
            continue

        points: list[str] = []
        for coordinate in outer_ring:
            if (
                isinstance(coordinate, (list, tuple))
                and len(coordinate) >= 2
            ):
                try:
                    longitude = float(coordinate[0])
                    latitude = float(coordinate[1])
                    if -90 <= latitude <= 90 and -180 <= longitude <= 180:
                        points.append(f"{latitude:.6f},{longitude:.6f}")
                except (TypeError, ValueError):
                    continue

        if len(points) >= 3:
            converted.append(" ".join(points))

    return converted


def is_nws_keepalive(feature: dict[str, Any]) -> bool:
    """Identify NWS transport/system heartbeat messages, not public alerts."""
    properties = feature.get("properties") or {}
    if not isinstance(properties, dict):
        return False
    identifier = (text_value(properties.get("id")) or text_value(feature.get("id")) or "").upper()
    event = (text_value(properties.get("event")) or "").strip().upper()
    # KEEPALIVE is the distinctive identifier signature observed in these
    # recurring NWS monitoring records. Require the test-event label too.
    return "KEEPALIVE" in identifier and event == "TEST MESSAGE"


def derive_record(feature: dict[str, Any]) -> dict[str, Any] | None:
    properties = feature.get("properties") or {}
    if not isinstance(properties, dict):
        return None

    # NWS feature.properties.id is the CAP identifier (a URN).
    cap_identifier = text_value(properties.get("id"))
    if not cap_identifier:
        feature_id = text_value(feature.get("id"))
        if feature_id:
            cap_identifier = feature_id.rstrip("/").split("/")[-1]
    if not cap_identifier:
        logging.warning("Skipping NWS feature without an alert identifier")
        return None

    geocode = properties.get("geocode") or {}
    if not isinstance(geocode, dict):
        geocode = {}

    states, county_codes = extract_state_and_county_codes(geocode)
    state_names = [STATE_NAMES[state] for state in states if state in STATE_NAMES]

    area_description = text_value(properties.get("areaDesc"))
    polygon_strings = geojson_to_cap_polygons(feature.get("geometry"))

    sent = parse_datetime(properties.get("sent"))
    effective = parse_datetime(properties.get("effective")) or parse_datetime(properties.get("onset"))
    expires = parse_datetime(properties.get("expires")) or parse_datetime(properties.get("ends"))
    now = datetime.now(timezone.utc)

    message_type = (text_value(properties.get("messageType")) or "Alert").lower()
    status_value = (text_value(properties.get("status")) or "actual").lower()

    if message_type == "cancel":
        record_status = "cancelled"
    elif expires and expires <= now:
        record_status = "expired"
    else:
        record_status = "active"

    # Preserve NWS test/exercise/system status in event_code so the website
    # can identify these separately from real-world ("Actual") alerts.
    event_code = status_value.upper()
    if status_value == "actual":
        event_code = text_value(properties.get("code")) or None

    raw_payload = {
        "feature": feature,
        "nws_status": status_value,
        "message_type": message_type,
        "references": properties.get("references"),
        "affectedZones": properties.get("affectedZones"),
    }

    return {
        "cap_identifier": cap_identifier,
        "sender": text_value(properties.get("sender")) or text_value(properties.get("senderName")),
        "source": "NWS",
        "event": text_value(properties.get("event")),
        "event_code": event_code,
        "alert_type": "NWS",
        "headline": text_value(properties.get("headline")) or text_value(properties.get("event")),
        "description": text_value(properties.get("description")),
        "instruction": text_value(properties.get("instruction")),
        "state": ", ".join(state_names) if state_names else None,
        "state_code": ", ".join(STATES for STATES in [
            STATE_FIPS[state] for state in states if state in STATE_FIPS
        ]) or None,
        "county": area_description,
        "county_code": ", ".join(county_codes) if county_codes else None,
        "area_description": area_description,
        "geocode": {
            "UGC": geocode.get("UGC") or [],
            "SAME": geocode.get("SAME") or [],
            "states": states,
            "counties": county_codes,
            "areas": [area_description] if area_description else [],
        },
        "polygon": polygon_strings or None,
        "circle": None,
        "issued_at": sent.isoformat() if sent else None,
        "effective_at": effective.isoformat() if effective else None,
        "expires_at": expires.isoformat() if expires else None,
        "status": record_status,
        "raw_cap": raw_payload,
        "updated_at": now.isoformat(),
    }


def make_nws_session() -> requests.Session:
    session = requests.Session()
    user_agent = os.getenv(
        "NWS_USER_AGENT",
        "IPAWS Alert Monitoring Service (https://ipaws-alerts.alexhanson1996.workers.dev/)",
    )
    session.headers.update({
        "User-Agent": user_agent,
        "Accept": "application/geo+json, application/ld+json;q=0.9, */*;q=0.8",
    })
    return session


def fetch_all_nws_alerts(
    session: requests.Session, timeout: int, max_pages: int, lookback_minutes: int
) -> list[dict[str, Any]]:
    """Fetch alerts issued within the recent lookback window."""
    url = NWS_ALERTS_URL
    since = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)
    params: dict[str, Any] | None = {
        "limit": PAGE_SIZE,
        "start": since.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    features: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_ids: set[str] = set()

    for page_number in range(1, max_pages + 1):
        if url in seen_urls:
            logging.warning("NWS pagination repeated a URL; stopping safely")
            break
        seen_urls.add(url)

        response = session.get(url, params=params, timeout=timeout)
        response.raise_for_status()
        payload = response.json()

        page_features = payload.get("features") or []
        if not isinstance(page_features, list):
            raise RuntimeError("Unexpected NWS response: 'features' is not a list")

        new_on_page = 0
        for feature in page_features:
            properties = feature.get("properties") or {}
            identifier = text_value(properties.get("id")) or text_value(feature.get("id"))
            if identifier and identifier in seen_ids:
                continue
            if identifier:
                seen_ids.add(identifier)
            features.append(feature)
            new_on_page += 1

        logging.info(
            "Fetched NWS page %s: %s features (%s new; %s total)",
            page_number, len(page_features), new_on_page, len(features),
        )

        pagination = payload.get("pagination") or {}
        next_url = pagination.get("next") if isinstance(pagination, dict) else None
        cursor = pagination.get("cursor") if isinstance(pagination, dict) else None

        if next_url:
            parsed = urlparse(next_url)
            if parsed.scheme != "https" or parsed.netloc != NWS_API_HOST:
                raise RuntimeError("NWS API returned an unexpected pagination URL; refusing to follow it")
            url = next_url
            params = None
        elif cursor:
            url = NWS_ALERTS_URL
            params = {"limit": PAGE_SIZE, "cursor": cursor}
        else:
            break

        # NWS recommends conservative polling. A short pause between pages
        # also avoids hammering the API during a large seven-day response.
        time.sleep(0.25)
    else:
        logging.warning(
            "Reached NWS_MAX_PAGES=%s; remaining pages, if any, were not fetched",
            max_pages,
        )

    return features


def chunks(items: list[Any], size: int):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def get_existing_sources(
    session: requests.Session,
    supabase_url: str,
    supabase_key: str,
    identifiers: list[str],
    timeout: int,
) -> dict[str, str]:
    """Look up existing CAP IDs so an NWS copy never overwrites FEMA data."""
    existing: dict[str, str] = {}
    endpoint = f"{supabase_url.rstrip('/')}/rest/v1/{SUPABASE_TABLE}"
    headers = {
    "apikey": supabase_key,
    "Authorization": f"Bearer {supabase_key}",
    "Accept": "application/json",
}

    # Keep the PostgREST URL short. CAP identifiers are long URNs, and
    # larger `in.(...)` filters can trigger HTTP 404 responses at the API
    # gateway even when the table and credentials are valid.
    for batch in chunks(identifiers, EXISTING_LOOKUP_BATCH_SIZE):
        in_filter = "in.(" + ",".join(batch) + ")"
        response = session.get(
            endpoint,
            headers=headers,
            params={
                "select": "cap_identifier,source",
                "cap_identifier": in_filter,
            },
            timeout=timeout,
        )
        if not response.ok:
            logging.error(
                "Supabase existing-alert lookup failed (HTTP %s): %s",
                response.status_code,
                response.text[:2000],
            )
            response.raise_for_status()
        for row in response.json():
            identifier = row.get("cap_identifier")
            if identifier:
                existing[identifier] = str(row.get("source") or "")

    return existing


def upsert_records(
    session: requests.Session,
    supabase_url: str,
    supabase_key: str,
    records: list[dict[str, Any]],
    timeout: int,
) -> int:
    if not records:
        return 0

    identifiers = [record["cap_identifier"] for record in records]
    existing_sources = get_existing_sources(
        session, supabase_url, supabase_key, identifiers, timeout
    )

    publishable: list[dict[str, Any]] = []
    skipped_fema = 0

    for record in records:
        existing_source = existing_sources.get(record["cap_identifier"], "")
        # FEMA is the primary source. If FEMA already owns this CAP ID,
        # retain its record rather than allowing the NWS copy to overwrite it.
        if "FEMA" in existing_source.upper():
            skipped_fema += 1
            continue
        publishable.append(record)

    if skipped_fema:
        logging.info(
            "Skipped %s NWS records whose CAP identifiers already exist from FEMA",
            skipped_fema,
        )

    endpoint = f"{supabase_url.rstrip('/')}/rest/v1/{SUPABASE_TABLE}"
    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }

    published = 0
    for batch in chunks(publishable, UPSERT_BATCH_SIZE):
        response = session.post(
            endpoint,
            params={"on_conflict": "cap_identifier"},
            headers=headers,
            json=batch,
            timeout=timeout,
        )
        if not response.ok:
            logging.error(
                "Supabase upsert failed (HTTP %s): %s",
                response.status_code,
                response.text[:2000],
            )
            response.raise_for_status()
        published += len(batch)

    return published


def main() -> int:
    configure_logging()

    try:
        supabase_url = required_env("SUPABASE_URL")
        supabase_key = required_env("SUPABASE_SECRET_KEY")
        timeout = int(os.getenv("REQUEST_TIMEOUT", "30"))
        max_pages = int(os.getenv("NWS_MAX_PAGES", "20"))
        lookback_minutes = int(os.getenv("NWS_LOOKBACK_MINUTES", "25"))
        if timeout < 1 or max_pages < 1 or lookback_minutes < 1:
            raise ValueError("REQUEST_TIMEOUT, NWS_MAX_PAGES, and NWS_LOOKBACK_MINUTES must be positive integers")

        session = make_nws_session()

        logging.info("Starting NWS public alert publisher")
        logging.info(
            "Source: %s (last %s minutes; sent-time filter)",
            NWS_ALERTS_URL, lookback_minutes,
        )

        features = fetch_all_nws_alerts(session, timeout, max_pages, lookback_minutes)
        logging.info("Fetched %s unique NWS alert features", len(features))

        records: list[dict[str, Any]] = []
        skipped = 0
        skipped_keepalive = 0
        for feature in features:
            if is_nws_keepalive(feature):
                skipped_keepalive += 1
                continue
            record = derive_record(feature)
            if record:
                records.append(record)
            else:
                skipped += 1

        logging.info(
            "Prepared %s NWS records; skipped %s invalid features",
            len(records), skipped,
        )
        if skipped_keepalive:
            logging.info("Ignored %s NWS KEEPALIVE test heartbeat messages", skipped_keepalive)

        published = upsert_records(
            session, supabase_url, supabase_key, records, timeout
        )

        logging.info(
            "NWS publishing complete: %s records submitted to Supabase; "
            "%s fetched features; FEMA duplicates preserved",
            published, len(features),
        )
        return 0

    except requests.RequestException as exc:
        logging.exception("Network/API error while publishing NWS alerts: %s", exc)
        return 1
    except Exception as exc:
        logging.exception("NWS publisher failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
