#!/usr/bin/env python3
"""
NWS public alert publisher for the IPAWS Alert Monitoring Service.

Fetches NWS alerts issued during a configurable rolling lookback window
and publishes them to the existing Supabase public.alerts table.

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
    NWS_LOOKBACK_MINUTES  (default: 25)
    NWS_RETENTION_DAYS    (default: 14)

Each run requests alerts issued within the rolling lookback window.
Inactive NWS-only rows older than the retention window are deleted from
Supabase; FEMA-originated rows and active NWS alerts are preserved.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import requests


NWS_ALERTS_URL = "https://api.weather.gov/alerts"
NWS_API_HOST = "api.weather.gov"
SUPABASE_TABLE = "alerts"
PAGE_SIZE = 500
UPSERT_BATCH_SIZE = 100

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



def representative_alert_coordinate(geometry: Any) -> tuple[float, float] | None:
    """Return a broad representative (latitude, longitude) from NWS geometry."""
    if not isinstance(geometry, dict):
        return None
    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates")
    points: list[tuple[float, float]] = []

    def add_pair(pair: Any) -> None:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            try:
                lon, lat = float(pair[0]), float(pair[1])
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    points.append((lat, lon))
            except (TypeError, ValueError):
                pass

    if geometry_type == "Point":
        add_pair(coordinates)
    elif geometry_type == "Polygon" and isinstance(coordinates, list):
        if coordinates and isinstance(coordinates[0], list):
            for pair in coordinates[0]:
                add_pair(pair)
    elif geometry_type == "MultiPolygon" and isinstance(coordinates, list):
        for polygon in coordinates:
            if polygon and isinstance(polygon[0], list):
                for pair in polygon[0]:
                    add_pair(pair)

    if not points:
        return None
    return (
        sum(point[0] for point in points) / len(points),
        sum(point[1] for point in points) / len(points),
    )


def reverse_geocode_coordinates(
    session: requests.Session, latitude: float, longitude: float, timeout: int
) -> dict[str, str] | None:
    """Use the Census Bureau to resolve broad city/county/state context."""
    endpoint = "https://geocoding.geo.census.gov/geocoder/geographies/coordinates"
    params = {
        "x": f"{longitude:.6f}",
        "y": f"{latitude:.6f}",
        "benchmark": "Public_AR_Current",
        "vintage": "Current_Current",
        "format": "json",
    }
    try:
        response = session.get(
            endpoint, params=params, timeout=min(timeout, 12),
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        payload = response.json()
        geographies = payload.get("result", {}).get("geographies", {})
        state_rows = geographies.get("States", [])
        county_rows = geographies.get("Counties", [])
        place_rows = (
            geographies.get("Incorporated Places", [])
            or geographies.get("Census Designated Places", [])
        )
        state = state_rows[0] if state_rows else {}
        county = county_rows[0] if county_rows else {}
        place = place_rows[0] if place_rows else {}
        state_fips = str(state.get("STATE", "")).zfill(2) if state.get("STATE") else ""
        county_fips = str(county.get("COUNTY", "")).zfill(3) if county.get("COUNTY") else ""
        return {
            "state": str(state.get("NAME", "")).strip(),
            "state_fips": state_fips,
            "county": str(county.get("NAME", "")).strip(),
            "county_fips": county_fips,
            "city": str(place.get("NAME", "")).strip(),
            "latitude": f"{latitude:.6f}",
            "longitude": f"{longitude:.6f}",
            "source": "US Census Bureau geographies lookup",
        }
    except Exception as exc:
        logging.warning(
            "Could not reverse-geocode NWS alert coordinates %.5f, %.5f: %s",
            latitude, longitude, exc,
        )
        return None


def is_generic_area_description(value: Any) -> bool:
    """Identify placeholder area text that does not tell users where an alert is."""
    normalized = re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
    return normalized in {
        "affectedarea", "unknown", "unspecified", "locationunavailable", "area"
    }


def derive_record(
    feature: dict[str, Any],
    session: requests.Session | None = None,
    timeout: int = 30,
) -> dict[str, Any] | None:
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
    geometry = feature.get("geometry")
    polygon_strings = geojson_to_cap_polygons(geometry)

    # Some alerts (including location-specific emergency messages) provide
    # coordinates but omit useful area/state text or geocodes. Preserve all
    # source-supplied geography; only use Census lookup to fill missing fields.
    coordinate_location = None
    generic_area = is_generic_area_description(area_description)
    if session is not None and (not area_description or not state_names or generic_area):
        representative = representative_alert_coordinate(geometry)
        if representative:
            coordinate_location = reverse_geocode_coordinates(
                session, representative[0], representative[1], timeout
            )
            if coordinate_location:
                if not states and coordinate_location.get("state_fips"):
                    state_abbr = next(
                        (abbr for abbr, fips in STATE_FIPS.items()
                         if fips == coordinate_location["state_fips"]),
                        None,
                    )
                    if state_abbr:
                        states.append(state_abbr)
                        state_names.append(STATE_NAMES[state_abbr])
                if not county_codes and coordinate_location.get("state_fips") and coordinate_location.get("county_fips"):
                    county_codes.append(
                        coordinate_location["state_fips"] + coordinate_location["county_fips"]
                    )
                if not area_description or generic_area:
                    locality = []
                    if coordinate_location.get("city"):
                        locality.append(coordinate_location["city"])
                    if coordinate_location.get("county"):
                        locality.append(coordinate_location["county"])
                    if coordinate_location.get("state"):
                        locality.append(coordinate_location["state"])
                    if locality:
                        area_description = (
                            "Near " + ", ".join(locality)
                            + " (location estimated from alert coordinates)"
                        )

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
        # Prefer the human-readable originator name; sender is often a
        # technical NWS mailbox address.
        "sender": text_value(properties.get("senderName")) or text_value(properties.get("sender")),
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
            "coordinate_location": coordinate_location,
            "message_type": message_type,
            "references": [
                str(item.get("identifier") or item.get("id") or "").strip()
                for item in (properties.get("references") or [])
                if isinstance(item, dict)
                and str(item.get("identifier") or item.get("id") or "").strip()
            ] if isinstance(properties.get("references") or [], list) else [],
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
    session: requests.Session,
    timeout: int,
    max_pages: int,
    lookback_minutes: int,
) -> list[dict[str, Any]]:
    """Fetch NWS alerts issued during the rolling lookback window."""
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=lookback_minutes)

    url = NWS_ALERTS_URL
    params: dict[str, Any] | None = {
        "start": start_time.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "end": end_time.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "limit": PAGE_SIZE,
    }
    features: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_ids: set[str] = set()

    logging.info(
        "NWS issue-time window: %s through %s (%s-minute lookback)",
        params["start"], params["end"], lookback_minutes,
    )

    for page_number in range(1, max_pages + 1):
        request_key = url + (str(params) if params else "")
        if request_key in seen_urls:
            logging.warning("NWS pagination repeated a URL; stopping safely")
            break
        seen_urls.add(request_key)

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
                raise RuntimeError(
                    "NWS API returned an unexpected pagination URL; refusing to follow it"
                )
            url = next_url
            params = None
        elif cursor:
            url = NWS_ALERTS_URL
            params = {
                "start": start_time.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "end": end_time.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "limit": PAGE_SIZE,
                "cursor": cursor,
            }
        else:
            break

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

    for batch in chunks(identifiers, UPSERT_BATCH_SIZE):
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
        "Accept": "application/json",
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


def reconcile_referenced_alerts(
    session: requests.Session,
    supabase_url: str,
    supabase_key: str,
    records: list[dict[str, Any]],
    timeout: int,
) -> int:
    """Archive prior CAP records named by an NWS Update or Cancel message."""
    endpoint = f"{supabase_url.rstrip('/')}/rest/v1/{SUPABASE_TABLE}"
    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    changes: dict[str, str] = {}
    for record in records:
        geocode = record.get("geocode") or {}
        message_type = str(geocode.get("message_type") or "").lower()
        if message_type not in {"cancel", "update"}:
            continue
        new_status = "cancelled" if message_type == "cancel" else "updated"
        for identifier in geocode.get("references") or []:
            identifier = str(identifier).strip()
            if identifier and identifier != record.get("cap_identifier"):
                changes[identifier] = new_status

    changed = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    for identifier, new_status in changes.items():
        response = session.patch(
            endpoint,
            params={"cap_identifier": f"eq.{identifier}", "status": "eq.active"},
            headers=headers,
            json={"status": new_status, "updated_at": now_iso},
            timeout=timeout,
        )
        if not response.ok:
            logging.error(
                "Supabase reference reconciliation failed for %s (HTTP %s): %s",
                identifier, response.status_code, response.text[:2000],
            )
            response.raise_for_status()
        changed += 1
        logging.info("Marked referenced CAP alert %s as %s.", identifier, new_status)
    logging.info("CAP reference reconciliation complete: %d referenced alert(s) updated.", changed)
    return changed


def delete_old_nws_alerts(
    session: requests.Session,
    supabase_url: str,
    supabase_key: str,
    retention_days: int,
    timeout: int,
) -> None:
    """Delete only expired/cancelled NWS-only rows older than the retention window.

    Exact source matching protects FEMA records, including records that share a
    CAP identifier with an NWS alert. Active NWS alerts are also retained.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days))
    cutoff_text = cutoff.isoformat(timespec="seconds").replace("+00:00", "Z")
    endpoint = f"{supabase_url.rstrip('/')}/rest/v1/{SUPABASE_TABLE}"
    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Accept": "application/json",
        "Prefer": "return=minimal",
    }
    response = session.delete(
        endpoint,
        headers=headers,
        params={
            "source": "eq.NWS",
            "issued_at": f"lt.{cutoff_text}",
            "status": "neq.active",
        },
        timeout=timeout,
    )
    if not response.ok:
        logging.error(
            "NWS retention cleanup failed (HTTP %s): %s",
            response.status_code, response.text[:2000],
        )
        response.raise_for_status()
    logging.info(
        "NWS retention cleanup completed: removed inactive NWS-only records "
        "issued before %s (retention=%s days)",
        cutoff_text, retention_days,
    )


def main() -> int:
    configure_logging()

    try:
        supabase_url = required_env("SUPABASE_URL")
        supabase_key = required_env("SUPABASE_SECRET_KEY")
        timeout = int(os.getenv("REQUEST_TIMEOUT", "30"))
        max_pages = int(os.getenv("NWS_MAX_PAGES", "20"))
        lookback_minutes = int(os.getenv("NWS_LOOKBACK_MINUTES", "25"))
        retention_days = int(os.getenv("NWS_RETENTION_DAYS", "14"))
        if timeout < 1 or max_pages < 1 or lookback_minutes < 1 or retention_days < 1:
            raise ValueError(
                "REQUEST_TIMEOUT, NWS_MAX_PAGES, NWS_LOOKBACK_MINUTES, and "
                "NWS_RETENTION_DAYS must be positive integers"
            )

        session = make_nws_session()

        logging.info("Starting NWS public alert publisher")
        logging.info(
            "Source: %s (rolling %s-minute issue-time window)",
            NWS_ALERTS_URL, lookback_minutes,
        )

        features = fetch_all_nws_alerts(
            session, timeout, max_pages, lookback_minutes
        )
        logging.info("Fetched %s unique NWS alert features", len(features))

        records: list[dict[str, Any]] = []
        skipped = 0
        for feature in features:
            record = derive_record(feature, session=session, timeout=timeout)
            if record:
                records.append(record)
            else:
                skipped += 1

        logging.info(
            "Prepared %s NWS records; skipped %s invalid features",
            len(records), skipped,
        )

        published = upsert_records(
            session, supabase_url, supabase_key, records, timeout
        )
        reconciled = reconcile_referenced_alerts(
            session, supabase_url, supabase_key, records, timeout
        )

        # Keep the NWS archive manageable. FEMA records are never eligible for
        # this deletion because cleanup matches source exactly to "NWS".
        delete_old_nws_alerts(
            session, supabase_url, supabase_key, retention_days, timeout
        )

        logging.info(
            "NWS publishing complete: %s records submitted to Supabase; %s earlier "
            "alerts cancelled or superseded; %s fetched features; FEMA duplicates "
            "preserved; NWS retention=%s days",
            published, reconciled, len(features), retention_days,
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
