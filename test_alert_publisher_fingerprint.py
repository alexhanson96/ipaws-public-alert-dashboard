"""Offline regression tests for publisher change detection; no live alerts or DB."""
import copy
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse

from alert_publisher_fingerprint import (
    LookupURLTooLong, MAX_LOOKUP_URL_LENGTH, lookup_batches, lookup_existing_records,
    lookup_params, prepare_publishable, publisher_fingerprint,
)
import fema_public_alert_publisher as fema
import nws_public_alert_publisher as nws

ENDPOINT = "https://example.test/rest/v1/alerts"


def fixture(identifier="example-alert", source="NWS", status="active", **changes):
    return {
        "cap_identifier": identifier, "source": source, "status": status,
        "headline": "Offline test fixture", "description": "Synthetic test content", 
        "raw_cap": {"b": [1, 2], "a": "test"}, "geocode": {"SAME": ["055109"]},
        "expires_at": "2026-12-30T18:00:00+00:00", "updated_at": "2026-12-30T12:00:00+00:00",
        **changes,
    }


def metadata(record):
    return {key: record.get(key) for key in ("cap_identifier", "source", "status", "publisher_fingerprint")}


def stored(record):
    return {**record, "publisher_fingerprint": publisher_fingerprint(record)}


def ids_from(params):
    value = params["cap_identifier"]
    assert value.startswith("in.(") and value.endswith(")")
    return json.loads("[" + value[4:-1] + "]")


class Response:
    def __init__(self, result=None, status=200):
        self.result = result
        self.status = self.status_code = status
        self.ok = 200 <= status < 300
        self.text = json.dumps(result)
    def json(self): return self.result
    def read(self): return self.text.encode()
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def raise_for_status(self):
        if not self.ok: raise RuntimeError(f"HTTP {self.status}")


class FakeDatabase:
    def __init__(self):
        self.rows = {}
        self.writes = []
        self.lookups = []
        self.fail_lookup = False
    def get(self, _url, *, params, **_):
        if self.fail_lookup: return Response({"error": "fixture"}, 500)
        self.lookups.append(params)
        assert params["select"] == "cap_identifier,source,status,publisher_fingerprint"
        return Response([metadata(self.rows[i]) for i in ids_from(params) if i in self.rows])
    def post(self, _url, *, params, json, **_):
        assert params["on_conflict"] == "cap_identifier"
        for record in json:
            assert record["publisher_fingerprint"].startswith("v1:")
            self.rows[record["cap_identifier"]] = copy.deepcopy(record)
            self.writes.append(copy.deepcopy(record))
        return Response(None, 204)
    def urlopen(self, request, **_):
        params = {k: v[0] for k, v in parse_qs(urlparse(request.full_url).query).items()}
        if request.method == "GET":
            if self.fail_lookup:
                raise HTTPError(request.full_url, 500, "fixture", {}, None)
            return self.get(request.full_url, params=params)
        if request.method == "POST":
            return self.post(request.full_url, params=params, json=json.loads(request.data))
        if request.method == "PATCH":
            identifier = params["cap_identifier"][3:]
            if identifier in self.rows and self.rows[identifier]["status"] == "active":
                self.rows[identifier].update(json.loads(request.data))
            return Response(None, 204)
        raise AssertionError("unexpected request")


class TestFingerprint(unittest.TestCase):
    def test_content_and_timestamps(self):
        first = fixture()
        again = {**first, "updated_at": "later", "created_at": "unused", "raw_cap": {"a": "test", "b": [1, 2]}}
        self.assertEqual(publisher_fingerprint(first), publisher_fingerprint(again))
        self.assertNotEqual(publisher_fingerprint(first), publisher_fingerprint({**first, "description": "changed"}))
        self.assertNotEqual(publisher_fingerprint(first), publisher_fingerprint({**first, "raw_cap": {"b": [2, 1], "a": "test"}}))

    def test_status_and_source_priority(self):
        first = fixture()
        existing = {first["cap_identifier"]: metadata(stored(first))}
        self.assertEqual(prepare_publishable([first], existing), ([], 1, 0))
        expired = {**first, "status": "expired"}
        changed, _, _ = prepare_publishable([expired], existing)
        self.assertEqual(changed[0]["status"], "expired")
        for terminal in ("cancelled", "updated"):
            old = {first["cap_identifier"]: {**existing[first["cap_identifier"]], "status": terminal}}
            self.assertEqual(prepare_publishable([first, expired], old), ([], 2, 0))
            changed, _, _ = prepare_publishable([{**first, "headline": "changed"}], old)
            self.assertEqual(changed[0]["status"], terminal)
        old_fema = {first["cap_identifier"]: metadata(stored({**first, "source": "FEMA WEA"}))}
        self.assertEqual(prepare_publishable([first], old_fema, preserve_fema=True), ([], 0, 1))
        changed, _, _ = prepare_publishable([{**first, "source": "FEMA WEA"}], existing)
        self.assertEqual(changed[0]["source"], "FEMA WEA")
        legacy = {first["cap_identifier"]: {**metadata(stored(first)), "publisher_fingerprint": None}}
        changed, _, _ = prepare_publishable([first], legacy)
        self.assertEqual(len(changed), 1)
        self.assertNotIn("publisher_fingerprint", first)
        self.assertEqual(first["status"], "active")

    def test_batching_escaping_and_split(self):
        identifiers = [f'urn:example:cap:{i}.long,with(parentheses)"quote"\\slash' for i in range(100)]
        batches = list(lookup_batches(ENDPOINT, identifiers))
        self.assertEqual([i for batch in batches for i in batch], identifiers)
        self.assertTrue(all(len(ENDPOINT) + 1 + len(urlencode(lookup_params(batch))) <= MAX_LOOKUP_URL_LENGTH for batch in batches))
        self.assertTrue(any(len(batch) > 5 for batch in batches))
        calls = []
        def fetch(params):
            ids = ids_from(params)
            calls.append(ids)
            if len(ids) > 3: raise LookupURLTooLong("fixture")
            return [metadata(stored(fixture(i))) for i in ids]
        rows = lookup_existing_records(ENDPOINT, identifiers, fetch)
        self.assertEqual(set(rows), set(identifiers))
        self.assertTrue(any(len(batch) > 3 for batch in calls))
        with self.assertRaises(RuntimeError):
            lookup_existing_records(ENDPOINT, ["x"], lambda _: [{"cap_identifier": "x"}])

    def test_fema_no_rewrite_and_reference_reconciliation(self):
        db = FakeDatabase()
        original = fixture(source="FEMA EAS")
        cancel = fixture("cancel-message", source="FEMA EAS", status="cancelled", geocode={"message_type": "cancel", "references": [original["cap_identifier"]]})
        with patch.object(fema, "SUPABASE_URL", "https://example.test"), patch.object(fema, "SUPABASE_SECRET_KEY", "fixture"), patch.object(fema.urllib.request, "urlopen", db.urlopen):
            self.assertEqual(fema.supabase_upsert([original]), 1)
            self.assertEqual(fema.supabase_upsert([{**original, "updated_at": "next run"}]), 0)
            self.assertEqual(db.rows[original["cap_identifier"]]["updated_at"], original["updated_at"])
            self.assertEqual(fema.supabase_upsert([original, cancel]), 1)
            fema.reconcile_referenced_alerts([original, cancel])
            self.assertEqual(db.rows[original["cap_identifier"]]["status"], "cancelled")
            self.assertEqual(fema.supabase_upsert([{**original, "updated_at": "again"}, cancel]), 0)
            self.assertEqual(db.rows[original["cap_identifier"]]["status"], "cancelled")
            self.assertEqual(fema.supabase_upsert([{**original, "headline": "new content"}]), 1)
            self.assertEqual(db.rows[original["cap_identifier"]]["status"], "cancelled")
            with patch.object(fema, "fetch_all_fema_alerts", return_value=[cancel]), patch.object(fema, "notify_subscription_worker", return_value=0) as email, patch.object(fema, "reconcile_referenced_alerts", return_value=0) as reconcile:
                fema.main()
                email.assert_called_once_with([cancel])
                reconcile.assert_called_once_with([cancel])
        self.assertEqual(len(db.writes), 3)

    def test_nws_existing_source_and_real_change(self):
        db = FakeDatabase()
        nws_record = fixture("nws-record")
        fema_duplicate = fixture("fema-record", source="FEMA WEA")
        db.rows["fema-record"] = stored(fema_duplicate)
        call = lambda records: nws.upsert_records(db, "https://example.test", "fixture", records, 30)
        self.assertEqual(call([nws_record, fixture("fema-record")]), 1)
        self.assertEqual(call([{**nws_record, "updated_at": "next run"}]), 0)
        self.assertEqual(call([{**nws_record, "polygon": ["44,-92 44,-91 45,-91"]}]), 1)
        self.assertEqual(db.rows["fema-record"]["source"], "FEMA WEA")
        db.fail_lookup = True
        with self.assertRaises(RuntimeError): call([fixture("new-id")])
        self.assertEqual(len(db.writes), 2)


if __name__ == "__main__":
    unittest.main()
