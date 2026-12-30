#!/usr/bin/env python3
"""
FEMA-only public IPAWS alert publisher.

Fetches CAP alerts from the FEMA EAS and FEMA PublicWEA recent feeds and
upserts them into the public.alerts Supabase table.

This script is intentionally separate from the existing GlobalEAS/email
monitor. It does not contact GlobalEAS or send email directly. When configured,
it securely hands FEMA CAP records to the separate public subscription Worker.

Required environment variables:
  SUPABASE_URL
  SUPABASE_SECRET_KEY

Optional environment variables:
  FEMA_EAS_ENABLED=true
  FEMA_EAS_BASE_URL=https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest/eas/recent/
  FEMA_EAS_LOOKBACK_MINUTES=25
  FEMA_WEA_ENABLED=true
  FEMA_WEA_BASE_URL=https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest/PublicWEA/recent/
  FEMA_WEA_LOOKBACK_MINUTES=25
  REQUEST_TIMEOUT=30
  USER_AGENT=FEMA-IPAWS-Public-Alert-Publisher/1.0
  LOG_LEVEL=INFO
  SUPABASE_WRITE_TEST_ENABLED=false  # temporary database write test
  SUBSCRIPTION_WORKER_URL=https://ipaws-email-subscriptions.alexhanson1996.workers.dev
  SUBSCRIPTION_DISPATCH_SECRET=<shared secret configured in GitHub and Cloudflare>
"""

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from alert_publisher_fingerprint import (
    LookupURLTooLong, lookup_existing_records, prepare_publishable,
)


# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY", "").strip()

FEMA_EAS_ENABLED = os.getenv("FEMA_EAS_ENABLED", "true").lower() in {
    "1", "true", "yes"
}
FEMA_EAS_BASE_URL = os.getenv(
    "FEMA_EAS_BASE_URL",
    "https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest/eas/recent/",
).strip()
FEMA_EAS_LOOKBACK_MINUTES = int(
    os.getenv("FEMA_EAS_LOOKBACK_MINUTES", "25")
)

FEMA_WEA_ENABLED = os.getenv("FEMA_WEA_ENABLED", "true").lower() in {
    "1", "true", "yes"
}
FEMA_WEA_BASE_URL = os.getenv(
    "FEMA_WEA_BASE_URL",
    "https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest/PublicWEA/recent/",
).strip()
FEMA_WEA_LOOKBACK_MINUTES = int(
    os.getenv("FEMA_WEA_LOOKBACK_MINUTES", "25")
)

REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "30"))
USER_AGENT = os.getenv(
    "USER_AGENT", "FEMA-IPAWS-Public-Alert-Publisher/1.0"
)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
SUPABASE_TABLE = "alerts"
UPSERT_BATCH_SIZE = 100
SUPABASE_WRITE_TEST_ENABLED = os.getenv(
    "SUPABASE_WRITE_TEST_ENABLED", "false"
).lower() in {"1", "true", "yes"}

# Optional secure handoff to the public email-subscription Worker.
SUBSCRIPTION_WORKER_URL = os.getenv(
    "SUBSCRIPTION_WORKER_URL",
    "https://ipaws-email-subscriptions.alexhanson1996.workers.dev",
).strip().rstrip("/")
SUBSCRIPTION_DISPATCH_SECRET = os.getenv(
    "SUBSCRIPTION_DISPATCH_SECRET", ""
).strip()

US_STATE_FIPS = {
    "01": "Alabama", "02": "Alaska", "04": "Arizona",
    "05": "Arkansas", "06": "California", "08": "Colorado",
    "09": "Connecticut", "10": "Delaware", "12": "Florida",
    "13": "Georgia", "15": "Hawaii", "16": "Idaho",
    "17": "Illinois", "18": "Indiana", "19": "Iowa",
    "20": "Kansas", "21": "Kentucky", "22": "Louisiana",
    "23": "Maine", "24": "Maryland", "25": "Massachusetts",
    "26": "Michigan", "27": "Minnesota", "28": "Mississippi",
    "29": "Missouri", "30": "Montana", "31": "Nebraska",
    "32": "Nevada", "33": "New Hampshire", "34": "New Jersey",
    "35": "New Mexico", "36": "New York", "37": "North Carolina",
    "38": "North Dakota", "39": "Ohio", "40": "Oklahoma",
    "41": "Oregon", "42": "Pennsylvania", "44": "Rhode Island",
    "45": "South Carolina", "46": "South Dakota", "47": "Tennessee",
    "48": "Texas", "49": "Utah", "50": "Vermont",
    "51": "Virginia", "53": "Washington", "54": "West Virginia",
    "55": "Wisconsin", "56": "Wyoming",
}

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s: %(message)s",
)
log = logging.getLogger("fema-public-alert-publisher")


# ---------------------------------------------------------------------
# XML and CAP helpers
# ---------------------------------------------------------------------

def local_name(tag):
    return tag.rsplit("}", 1)[-1].lower()


def children(element, name):
    return [child for child in list(element)
            if local_name(child.tag) == name.lower()]


def first_text(element, name, default=""):
    found = children(element, name)
    if not found:
        return default
    return " ".join("".join(found[0].itertext()).split())


def all_text(element, name):
    return [
        " ".join("".join(node.itertext()).split())
        for node in children(element, name)
    ]


def parse_dt(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(
            value.strip().replace("Z", "+00:00")
        )
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def iso_or_none(value):
    parsed = parse_dt(value)
    return parsed.isoformat() if parsed else None


def xml_to_json(element):
    """Convert an XML element to a JSON-compatible structure."""
    result = {}

    for key, value in element.attrib.items():
        result[f"@{key}"] = value

    grouped = {}
    for child in list(element):
        key = local_name(child.tag)
        grouped.setdefault(key, []).append(xml_to_json(child))

    for key, values in grouped.items():
        result[key] = values[0] if len(values) == 1 else values

    text_value = (element.text or "").strip()
    if text_value:
        if result:
            result["#text"] = text_value
        else:
            return text_value

    return result


def http_get(url):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml, application/xml, text/xml, */*",
        },
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        return response.read()


def geocode_state_county(item):
    value = re.sub(r"\D", "", str(item.get("value", "")))
    name = str(item.get("valueName", "")).lower()

    # SAME county code: 0 + 2-digit state + 3-digit county.
    if len(value) == 6 and value.startswith("0"):
        return value[1:3], value[3:6]

    # Five-digit FIPS/SAME-style state+county code.
    if len(value) == 5 and ("fips" in name or "same" in name):
        return value[:2], value[2:5]

    # State-only FIPS code.
    if len(value) == 2 and ("fips" in name or "same" in name):
        return value, None

    return None, None


def representative_alert_coordinate(polygons, circles):
    """Return one representative (latitude, longitude) from CAP geometry."""
    # A CAP circle explicitly provides its center; prefer it over polygon math.
    for circle in circles or []:
        match = re.match(
            r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)",
            str(circle),
        )
        if match:
            lat, lon = float(match.group(1)), float(match.group(2))
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                return lat, lon

    # For polygon-only alerts, average the vertices as a broad locality hint.
    # This is not presented as the alert's precise affected-area center.
    for polygon in polygons or []:
        points = []
        for pair in str(polygon).split():
            match = re.fullmatch(
                r"(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)", pair
            )
            if not match:
                continue
            lat, lon = float(match.group(1)), float(match.group(2))
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                points.append((lat, lon))
        if points:
            return (
                sum(point[0] for point in points) / len(points),
                sum(point[1] for point in points) / len(points),
            )
    return None




def is_generic_area_description(value):
    """Return True for feed placeholders that do not identify a real place."""
    text = re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
    return text in {"affectedarea", "unknown", "unspecified", "locationunavailable", "area"}


def reverse_geocode_coordinates(latitude, longitude):
    """Look up broad US geography for coordinates using the Census API."""
    params = urlencode({
        "x": f"{longitude:.6f}",
        "y": f"{latitude:.6f}",
        "benchmark": "Public_AR_Current",
        "vintage": "Current_Current",
        "format": "json",
    })
    url = (
        "https://geocoding.geo.census.gov/geocoder/geographies/coordinates?"
        + params
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=min(REQUEST_TIMEOUT, 12)) as response:
            payload = json.loads(response.read().decode("utf-8"))
        geographies = (
            payload.get("result", {})
            .get("geographies", {})
        )
        states = geographies.get("States", [])
        counties = geographies.get("Counties", [])
        places = (
            geographies.get("Incorporated Places", [])
            or geographies.get("Census Designated Places", [])
        )
        state = states[0] if states else {}
        county = counties[0] if counties else {}
        place = places[0] if places else {}
        return {
            "state": str(state.get("NAME", "")).strip(),
            "state_fips": str(state.get("STATE", "")).zfill(2),
            "county": str(county.get("NAME", "")).strip(),
            "county_fips": (
                str(county.get("COUNTY", "")).zfill(3)
                if county.get("COUNTY") else ""
            ),
            "city": str(place.get("NAME", "")).strip(),
            "latitude": latitude,
            "longitude": longitude,
            "source": "US Census Bureau geographies lookup",
        }
    except Exception as exc:
        log.warning(
            "Could not reverse-geocode alert coordinates %.5f, %.5f: %s",
            latitude, longitude, exc,
        )
        return None


def choose_info(root):
    infos = children(root, "info")
    if not infos:
        return None
    for info in infos:
        language = first_text(info, "language").lower()
        if language.startswith("en"):
            return info
    return infos[0]


def parse_cap(xml_bytes, feed_name):
    root = ET.fromstring(xml_bytes)
    if local_name(root.tag) != "alert":
        root = next(
            (node for node in root.iter()
             if local_name(node.tag) == "alert"),
            None,
        )
    if root is None:
        raise ValueError("FEMA feed item did not contain a CAP alert element.")

    identifier = first_text(root, "identifier")
    if not identifier:
        raise ValueError("CAP alert is missing its identifier.")

    sent = first_text(root, "sent")
    info = choose_info(root)

    event = first_text(info, "event") if info is not None else ""
    headline = first_text(info, "headline") if info is not None else ""
    description = first_text(info, "description") if info is not None else ""
    instruction = first_text(info, "instruction") if info is not None else ""
    effective = (
        first_text(info, "effective") or first_text(info, "onset")
        if info is not None else ""
    )
    expires = first_text(info, "expires") if info is not None else ""

    event_codes = []
    same_codes = []
    block_channels = []
    for info_node in children(root, "info"):
        for parameter in children(info_node, "parameter"):
            value_name = first_text(parameter, "valueName").strip().upper()
            value = first_text(parameter, "value").strip()
            if value_name == "BLOCKCHANNEL" and value:
                for channel in re.split(r"[,;\s]+", value):
                    if channel and channel not in block_channels:
                        block_channels.append(channel)
        for code_node in children(info_node, "eventCode"):
            value_name = first_text(code_node, "valueName")
            value = first_text(code_node, "value")
            if value_name or value:
                event_codes.append({"valueName": value_name, "value": value})
                if "same" in value_name.lower() and value:
                    same_codes.append(value.upper())

    for code_node in children(root, "code"):
        value_name = code_node.attrib.get("valueName", "")
        value = " ".join("".join(code_node.itertext()).split())
        if value_name or value:
            event_codes.append({"valueName": value_name, "value": value})
            if "same" in value_name.lower() and value:
                same_codes.append(value.upper())

    known_codes = {
        "EAN", "EAT", "NIC", "NPT", "RMT", "RWT",
        "CEM", "LAE", "TOR", "SVR", "FFW",
    }
    if not same_codes:
        for item in event_codes:
            value = str(item.get("value", "")).upper()
            if value in known_codes:
                same_codes.append(value)

    event_code = next(iter(same_codes), "")

    all_geocodes = []
    area_descriptions = []
    polygons = []
    circles = []
    areas_json = []

    for info_node in children(root, "info"):
        for area in children(info_node, "area"):
            area_desc = first_text(area, "areaDesc")
            if area_desc and area_desc not in area_descriptions:
                area_descriptions.append(area_desc)

            area_geocodes = []
            for geo in children(area, "geocode"):
                item = {
                    "valueName": first_text(geo, "valueName"),
                    "value": first_text(geo, "value"),
                }
                area_geocodes.append(item)
                all_geocodes.append(item)

            area_polygons = all_text(area, "polygon")
            area_circles = all_text(area, "circle")
            polygons.extend(area_polygons)
            circles.extend(area_circles)

            areas_json.append({
                "areaDesc": area_desc,
                "geocodes": area_geocodes,
                "polygons": area_polygons,
                "circles": area_circles,
            })

    state_codes = []
    county_codes = []
    for item in all_geocodes:
        state_code, county_code = geocode_state_county(item)
        if state_code in US_STATE_FIPS:
            if state_code not in state_codes:
                state_codes.append(state_code)
            if county_code and county_code != "000":
                pair = (state_code, county_code)
                if pair not in county_codes:
                    county_codes.append(pair)

    state_names = [US_STATE_FIPS[code] for code in state_codes]
    # The table has one state/county text field. Keep every recognized
    # state/county in comma-separated form; the full codes remain in geocode.
    state_value = ", ".join(state_names)
    state_code_value = ", ".join(state_codes)
    county_code_value = ", ".join(
        f"{state_code}{county_code}" for state_code, county_code in county_codes
    )

    # Area descriptions are the best source-provided human-readable
    # geography; retain them all rather than guessing a county name.
    county_value = "; ".join(area_descriptions)
    generic_area = bool(area_descriptions) and all(
        is_generic_area_description(value) for value in area_descriptions
    )

    # Some WEA alerts contain placeholder text such as "AffectedArea" even
    # though the CAP message includes usable coordinates. Treat that text as
    # missing and resolve the coordinates to a nearby city/county/state.
    # Real source-provided geography continues to take priority.
    coordinate_location = None
    if not state_value or not county_value or generic_area:
        representative = representative_alert_coordinate(polygons, circles)
        if representative:
            coordinate_location = reverse_geocode_coordinates(*representative)
            if coordinate_location:
                if not state_value and coordinate_location["state"]:
                    state_value = coordinate_location["state"]
                if not state_code_value and coordinate_location["state_fips"] in US_STATE_FIPS:
                    state_code_value = coordinate_location["state_fips"]
                    if not state_value:
                        state_value = US_STATE_FIPS[state_code_value]
                    if state_code_value not in state_codes:
                        state_codes.append(state_code_value)
                if (not county_value or generic_area) and coordinate_location["county"]:
                    county_value = coordinate_location["county"]
                if not county_code_value and coordinate_location["state_fips"] in US_STATE_FIPS and coordinate_location["county_fips"].isdigit():
                    county_code_value = coordinate_location["state_fips"] + coordinate_location["county_fips"]
                    pair = (coordinate_location["state_fips"], coordinate_location["county_fips"])
                    if pair not in county_codes:
                        county_codes.append(pair)
                if not area_descriptions or generic_area:
                    area_descriptions = []
                    locality_parts = []
                    if coordinate_location["city"]:
                        locality_parts.append(coordinate_location["city"])
                    if coordinate_location["county"]:
                        locality_parts.append(coordinate_location["county"])
                    if coordinate_location["state"]:
                        locality_parts.append(coordinate_location["state"])
                    if locality_parts:
                        area_descriptions.append(
                            "Near " + ", ".join(locality_parts)
                            + " (location estimated from alert coordinates)"
                        )

    if event_code == "RWT":
        alert_type = "RWT"
    elif event_code == "CEM":
        alert_type = "CEM"
    elif feed_name == "WEA":
        alert_type = "WEA"
    elif feed_name == "EAS":
        alert_type = "EAS"
    else:
        alert_type = "OTHER"

    expires_dt = parse_dt(expires)
    msg_type = first_text(root, "msgType").strip().lower() or "alert"
    reference_text = first_text(root, "references").strip()
    referenced_ids = []
    # CAP references are whitespace-separated sender,identifier,sent tuples.
    for reference in reference_text.split():
        parts = reference.split(",", 2)
        if len(parts) >= 2 and parts[1].strip():
            referenced_ids.append(parts[1].strip())
    if msg_type == "cancel":
        record_status = "cancelled"
    elif expires_dt and expires_dt <= datetime.now(timezone.utc):
        record_status = "expired"
    else:
        record_status = "active"

    return {
        "cap_identifier": identifier,
        # The human-readable originator is in CAP info/senderName. The
        # top-level alert/sender is typically a technical email address.
        "sender": (first_text(info, "senderName") if info is not None else "")
                  or first_text(root, "sender"),
        "source": f"FEMA {feed_name}",
        "event": event,
        "event_code": event_code,
        "alert_type": alert_type,
        "headline": headline or event or "Emergency alert",
        "description": description,
        "instruction": instruction,
        "state": state_value,
        "state_code": state_code_value,
        "county": county_value,
        "county_code": county_code_value,
        "area_description": "; ".join(area_descriptions),
        "geocode": {
            "items": all_geocodes,
            "states": [
                {"name": US_STATE_FIPS[code], "fips": code}
                for code in state_codes
            ],
            "counties": [
                {"state_fips": state_code, "county_fips": county_code}
                for state_code, county_code in county_codes
            ],
            "areas": areas_json,
            "coordinate_location": coordinate_location,
            "blockchannel": block_channels,
            "message_type": msg_type,
            "references": list(dict.fromkeys(referenced_ids)),
        },
        "polygon": polygons,
        "circle": circles,
        "issued_at": iso_or_none(sent),
        "effective_at": iso_or_none(effective),
        "expires_at": iso_or_none(expires),
        "status": record_status,
        "raw_cap": xml_to_json(root),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------
# FEMA feed retrieval
# ---------------------------------------------------------------------

def fetch_fema_feed(feed_name, base_url, lookback_minutes):
    since = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)
    timestamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    feed_url = base_url.rstrip("/") + "/" + quote(timestamp, safe=":-TZ")
    log.info("Requesting FEMA %s feed since %s.", feed_name, timestamp)

    raw = http_get(feed_url)
    root = ET.fromstring(raw)

    if local_name(root.tag) == "alert":
        alert_nodes = [root]
    else:
        alert_nodes = [
            node for node in root.iter()
            if local_name(node.tag) == "alert"
        ]

    records = []
    seen = set()
    for node in alert_nodes:
        try:
            xml_bytes = ET.tostring(
                node, encoding="utf-8", xml_declaration=True
            )
            record = parse_cap(xml_bytes, feed_name)
            if record["cap_identifier"] not in seen:
                records.append(record)
                seen.add(record["cap_identifier"])
        except Exception:
            log.exception("Could not parse a CAP alert from FEMA %s.", feed_name)

    log.info("FEMA %s feed returned %d unique CAP alert(s).",
             feed_name, len(records))
    return records


def fetch_all_fema_alerts():
    collected = []
    successes = 0
    failures = 0

    feeds = []
    if FEMA_EAS_ENABLED:
        feeds.append(("EAS", FEMA_EAS_BASE_URL, FEMA_EAS_LOOKBACK_MINUTES))
    if FEMA_WEA_ENABLED:
        feeds.append(("WEA", FEMA_WEA_BASE_URL, FEMA_WEA_LOOKBACK_MINUTES))

    if not feeds:
        raise RuntimeError("Both FEMA feeds are disabled; nothing to publish.")

    for feed_name, base_url, lookback in feeds:
        try:
            collected.extend(fetch_fema_feed(feed_name, base_url, lookback))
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

def get_existing_alerts(records):
    endpoint = f"{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}"
    headers = {
        "apikey": SUPABASE_SECRET_KEY,
        "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }

    def fetch_rows(params):
        request = urllib.request.Request(
            f"{endpoint}?{urlencode(params)}", headers=headers, method="GET"
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 414):
                raise LookupURLTooLong("Supabase rejected the alert lookup URL.") from exc
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Supabase fingerprint lookup failed (HTTP {exc.code}): {detail}"
            ) from exc

    return lookup_existing_records(
        endpoint, [record["cap_identifier"] for record in records], fetch_rows
    )


def supabase_upsert(records):
    if not records:
        log.info("No new FEMA records in the requested lookback window.")
        return 0

    existing = get_existing_alerts(records)
    publishable, unchanged, _ = prepare_publishable(records, existing)
    log.info(
        "FEMA change detection: %d new/changed alert(s); %d unchanged skipped.",
        len(publishable), unchanged,
    )
    if not publishable:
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
    for start in range(0, len(publishable), UPSERT_BATCH_SIZE):
        batch = publishable[start:start + UPSERT_BATCH_SIZE]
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


def notify_subscription_worker(records):
    """Hand freshly fetched FEMA CAP records to the subscriber delivery Worker."""
    if not records:
        log.info("No FEMA records to pass to the email-subscription service.")
        return 0

    if not SUBSCRIPTION_DISPATCH_SECRET:
        log.warning(
            "Subscription delivery is not configured: "
            "SUBSCRIPTION_DISPATCH_SECRET is missing. No subscriber emails sent."
        )
        return 0

    if not SUBSCRIPTION_WORKER_URL.startswith("https://"):
        raise RuntimeError("SUBSCRIPTION_WORKER_URL must begin with https://.")

    endpoint = SUBSCRIPTION_WORKER_URL + "/api/dispatch-alerts"
    total_sent = 0

    # Keep each request bounded; the Worker accepts up to 200 records.
    for start in range(0, len(records), 100):
        batch = records[start:start + 100]
        body = json.dumps(
            {"alerts": batch}, ensure_ascii=False
        ).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {SUBSCRIPTION_DISPATCH_SECRET}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(
                request, timeout=max(REQUEST_TIMEOUT, 60)
            ) as response:
                response_body = response.read().decode("utf-8", errors="replace")
                if response.status not in (200, 201, 202):
                    raise RuntimeError(
                        f"Subscription Worker returned HTTP {response.status}: "
                        f"{response_body}"
                    )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Subscription Worker dispatch failed (HTTP {exc.code}): {detail}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"Could not reach subscription Worker: {exc}"
            ) from exc

        try:
            result = json.loads(response_body) if response_body else {}
        except json.JSONDecodeError:
            result = {}

        batch_sent = int(result.get("emails_sent", 0) or 0)
        total_sent += batch_sent
        log.info(
            "Subscription Worker processed batch: %d alert(s), %d email(s) sent, "
            "%d skipped, %d failed.",
            len(batch),
            batch_sent,
            int(result.get("skipped", 0) or 0),
            int(result.get("failed", 0) or 0),
        )

        if int(result.get("failed", 0) or 0) > 0:
            raise RuntimeError(
                "Subscription Worker reported one or more failed subscriber deliveries. "
                "The next scheduled publisher run will retry eligible failed deliveries."
            )

    return total_sent


def reconcile_referenced_alerts(records):
    """Archive earlier CAP messages explicitly superseded or cancelled by new messages."""
    endpoint = f"{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}"
    headers = {
        "apikey": SUPABASE_SECRET_KEY,
        "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
        "User-Agent": USER_AGENT,
    }
    now_iso = datetime.now(timezone.utc).isoformat()
    changes = {}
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
    for identifier, new_status in changes.items():
        query = urlencode({"cap_identifier": f"eq.{identifier}", "status": "eq.active"})
        request = urllib.request.Request(
            f"{endpoint}?{query}",
            data=json.dumps({"status": new_status, "updated_at": now_iso}).encode("utf-8"),
            headers=headers,
            method="PATCH",
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                if response.status not in (200, 204):
                    raise RuntimeError(f"Supabase returned HTTP {response.status}")
            changed += 1
            log.info("Marked referenced CAP alert %s as %s.", identifier, new_status)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Could not reconcile referenced CAP alert {identifier} "
                f"(HTTP {exc.code}): {detail}"
            ) from exc
    log.info("CAP reference reconciliation complete: %d referenced alert(s) updated.", changed)
    return changed


def run_supabase_write_test():
    """Opt-in synthetic test for inserts, unchanged skips, and true updates."""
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

    # Same CAP identifiers and content: no unnecessary second write.
    second_pass = supabase_upsert(test_records)
    if second_pass != 0:
        raise RuntimeError("Fingerprint test failed: unchanged rows were written again.")
    changed_records = [
        {**record, "instruction": "TEST ONLY: this synthetic record was updated.",
         "updated_at": datetime.now(timezone.utc).isoformat()}
        for record in test_records
    ]
    third_pass = supabase_upsert(changed_records)
    if third_pass != len(changed_records):
        raise RuntimeError("Fingerprint test failed: genuinely changed rows were skipped.")
    log.info("Supabase test passed: unchanged rows skipped; %d changed rows updated.", third_pass)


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
        "GlobalEAS is not contacted. Subscriber email delivery is delegated "
        "to the separate subscription Worker when configured.",
        "enabled" if FEMA_EAS_ENABLED else "disabled",
        FEMA_EAS_LOOKBACK_MINUTES,
        "enabled" if FEMA_WEA_ENABLED else "disabled",
        FEMA_WEA_LOOKBACK_MINUTES,
    )

    records = fetch_all_fema_alerts()
    published = supabase_upsert(records)
    # Even when every fetched row was unchanged, retry reference reconciliation
    # and email dispatch. A previous delivery may have failed or a referenced
    # original may have arrived late. Existing delivery deduplication still applies.
    reconciled = reconcile_referenced_alerts(records)
    subscriber_emails = notify_subscription_worker(records)

    if SUPABASE_WRITE_TEST_ENABLED:
        run_supabase_write_test()

    log.info(
        "Publisher run complete: %d unique FEMA alert(s) upserted; "
        "%d earlier alert(s) cancelled or superseded; %d subscriber email(s) sent.",
        published, reconciled, subscriber_emails,
    )


if __name__ == "__main__":
    main()
