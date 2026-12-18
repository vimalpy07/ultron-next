"""Only synthetic observations. Never discover a daemon or a user's trust file."""
import isolated_test_env
from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path
import unittest

from ultron_next import inference_privacy as p
from ultron_next.inference_privacy import Locality, Reason


EXE = "a" * 64
DIGEST = "b" * 64
ENTRY = {"name": "example:9b", "digest": DIGEST}
RECORD = {"version": 1, "executable_sha256": EXE, "models": [ENTRY]}


class StatusTests(unittest.TestCase):
    def test_true(self):
        self.assertIs(p.parse_cloud_status(b'{"cloud":{"disabled":true,"source":"env"}}'), True)

    def test_false(self):
        self.assertIs(p.parse_cloud_status('{"cloud":{"disabled":false}}'), False)

    def test_missing_or_malformed(self):
        for raw in (None, {}, "", b"\xff", "[1]", "{}", '{"cloud":null}', '{"cloud":{}}',
                    '{"cloud":{"disabled":true,"source":[]}}', '{"cloud":true}'):
            self.assertIsNone(p.parse_cloud_status(raw))

    def test_non_boolean(self):
        for value in (0, 1, "false", "true", None, [], {}, 1.0):
            self.assertIsNone(p.parse_cloud_status(json.dumps({"cloud": {"disabled": value}})))

    def test_ambiguous_status(self):
        for raw in ('{"cloud":{"disabled":false,"disabled":true}}',
                    '{"cloud":{},"cloud":{"disabled":true}}',
                    '{"cloud":{"disabled":true,"enabled":true}}',
                    '{"cloud":{"disabled":true},"error":"example"}'):
            self.assertIsNone(p.parse_cloud_status(raw))


class TrustTests(unittest.TestCase):
    def test_version_one(self):
        record = p.parse_trust(json.dumps(RECORD))
        self.assertEqual(record, p.TrustRecord(EXE, (p.ModelId(**ENTRY),)))
        with self.assertRaises(FrozenInstanceError):
            record.models[0].digest = "c" * 64

    def test_bad_version(self):
        for value in (True, 1.0, "1", 2, None):
            with self.assertRaises(ValueError):
                p.parse_trust(json.dumps(dict(RECORD, version=value)))

    def test_unknown_or_missing_fields(self):
        for obj in (dict(RECORD, extra=1), dict(RECORD, models=[]), dict(RECORD, models={}),
                    *({k: v for k, v in RECORD.items() if k != key} for key in RECORD)):
            with self.assertRaises(ValueError):
                p.parse_trust(json.dumps(obj))

    def test_ambiguous_or_incomplete_models(self):
        for rows in ([ENTRY, ENTRY], [ENTRY, dict(ENTRY, digest="d" * 64)],
                     [ENTRY, dict(ENTRY, name="another:4b")], [dict(ENTRY, extra=True)],
                     [{"name": "example:9b"}], [{"digest": DIGEST}], [None]):
            with self.assertRaises(ValueError):
                p.parse_trust(json.dumps(dict(RECORD, models=rows)))

    def test_reject_bad_digests(self):
        for value in (None, False, "b" * 63, "z" * 64, "B" * 64, "sha256:" + DIGEST):
            for record in (dict(RECORD, executable_sha256=value),
                           dict(RECORD, models=[dict(ENTRY, digest=value)])):
                with self.assertRaises(ValueError):
                    p.parse_trust(json.dumps(record))

    def test_invalid_names(self):
        for name in ("", "example", "Example:9b", "../model:9b", "example:cloud",
                     "example:9b-cloud", "https://example.invalid", None):
            with self.assertRaises(ValueError):
                p.parse_trust(json.dumps(dict(RECORD, models=[dict(ENTRY, name=name)])))

    def test_duplicate_json_keys(self):
        raw = json.dumps(RECORD)
        for key in ("version", "digest"):
            with self.assertRaises(ValueError):
                p.parse_trust(raw.replace(f'"{key}":', f'"{key}":null,"{key}":'))

    def test_sanitized_invalid_record(self):
        for raw in ("private-demo", '{"private-demo":NaN}', '{"private-demo":true}'):
            with self.assertRaises(ValueError) as caught:
                p.parse_trust(raw)
            self.assertNotIn("private-demo", str(caught.exception))

    def test_future_private_record_ignored(self):
        root = Path(__file__).resolve().parent
        # Keep the unit test usable without a Git executable or checkout.
        rules = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("*.json", rules)
        self.assertTrue(Path(p.TRUST_FILENAME).match("*.json"))


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self.trust = p.parse_trust(json.dumps(RECORD))
        self.runtime = p.RuntimeEvidence(p.RuntimeId(12, 100, EXE), True, True)
        self.model = p.ModelEvidence(p.ModelId(**ENTRY), frozenset({"completion", "vision"}),
                                     False, DIGEST)
        self.snapshot = p.Verification(self.runtime, self.model, 10, 20, 3)

    def decide(self, check=None, **changes):
        args = dict(operation="conversation", runtime_id=self.runtime.identity,
                    model_id=self.model.identity, now_ns=12, generation=3)
        return p.evaluate(check or self.snapshot, self.trust, **{**args, **changes})

    def test_allowed_operations(self):
        for op in ("conversation", "planning", "memory", "vision"):
            self.assertTrue(self.decide(operation=op).allowed)

    def test_snapshot_immutable(self):
        with self.assertRaises(FrozenInstanceError):
            self.snapshot.runtime.trusted = False

    def test_cloud_enabled_separate_from_locality(self):
        check = replace(self.snapshot, runtime=replace(self.runtime, cloud_disabled=False))
        result = self.decide(check)
        self.assertEqual(result.locality, Locality.LOCAL)
        self.assertEqual(result.reason, Reason.CLOUD)
        self.assertFalse(result.allowed)

    def test_untrusted_runtime(self):
        for flag in (False, 1, None):
            runtime = replace(self.runtime, trusted=flag)
            self.assertEqual(p.runtime_failure(runtime, self.trust), Reason.UNTRUSTED)

    def test_unverified_status(self):
        for status in (None, "true", 1):
            runtime = replace(self.runtime, cloud_disabled=status)
            self.assertEqual(p.runtime_failure(runtime, self.trust), Reason.STATUS)

    def test_missing_evidence(self):
        self.assertFalse(self.decide(replace(self.snapshot, runtime=None)).allowed)
        self.assertFalse(self.decide(replace(self.snapshot, model=None)).allowed)
        self.assertFalse(self.decide(runtime_id=None).allowed)
        self.assertFalse(self.decide(model_id=None).allowed)
        self.trust = None
        self.assertFalse(self.decide().allowed)

    def test_unapproved_executable(self):
        identity = replace(self.runtime.identity, executable_sha256="d" * 64)
        runtime = replace(self.runtime, identity=identity)
        self.assertEqual(p.runtime_failure(runtime, self.trust), Reason.UNTRUSTED)

    def test_remote_indicators(self):
        model = replace(self.model, remote=True, verified_local_digest=None)
        self.assertEqual(p.classify(model), Locality.REMOTE)
        remote = replace(model, identity=p.ModelId("example:9b-cloud", DIGEST), remote=False)
        self.assertEqual(p.classify(remote), Locality.REMOTE)
        self.assertEqual(self.decide(replace(self.snapshot, model=model)).reason, Reason.REMOTE)

    def test_conflicts(self):
        for model in (replace(self.model, remote=True),
                      replace(self.model, verified_local_digest="c" * 64)):
            result = self.decide(replace(self.snapshot, model=model))
            self.assertEqual(result.locality, Locality.CONTRADICTORY)
            self.assertEqual(result.reason, Reason.CONFLICT)

    def test_no_positive_local_evidence(self):
        for model in (replace(self.model, verified_local_digest=None), replace(self.model, remote=None),
                      replace(self.model, remote=0), replace(self.model, identity=None)):
            self.assertEqual(self.decide(replace(self.snapshot, model=model)).reason, Reason.UNKNOWN)

    def test_unapproved_identity_or_digest(self):
        for mid in (p.ModelId("another:9b", DIGEST), p.ModelId("example:9b", "c" * 64)):
            model = replace(self.model, identity=mid, verified_local_digest=mid.digest)
            self.assertEqual(self.decide(replace(self.snapshot, model=model),
                                         model_id=mid).reason, Reason.UNAPPROVED)

    def test_vision_needs_both_capabilities(self):
        for caps in ({"completion"}, {"vision"}, set()):
            check = replace(self.snapshot, model=replace(self.model, capabilities=frozenset(caps)))
            self.assertEqual(self.decide(check, operation="vision").reason, Reason.CAPABILITY)
            self.assertEqual(self.decide(check).allowed, "completion" in caps)

    def test_invalid_capabilities_and_operation(self):
        for caps in (None, ["completion"], frozenset({"completion", 1})):
            check = replace(self.snapshot, model=replace(self.model, capabilities=caps))
            self.assertFalse(self.decide(check).allowed)
        self.assertFalse(self.decide(operation="unexpected").allowed)

    def test_expiration_boundary(self):
        self.assertTrue(self.decide(now_ns=10).allowed)
        for now in (9, 20, 21, True, None, float("nan")):
            self.assertEqual(self.decide(now_ns=now).reason, Reason.STALE)

    def test_restarted_or_changed_process(self):
        for change in (dict(pid=13), dict(started_ns=101), dict(executable_sha256="c" * 64)):
            self.assertEqual(self.decide(runtime_id=replace(self.runtime.identity, **change)).reason,
                             Reason.STALE)

    def test_model_change_invalidates_snapshot(self):
        self.assertEqual(self.decide(model_id=p.ModelId("example:9b", "d"*64)).reason, Reason.STALE)

    def test_revocation_generation(self):
        for epoch in (2, 4, -1, True):
            self.assertFalse(self.decide(generation=epoch).allowed)

    def test_empty_or_mutable_trust_rejected(self):
        with self.assertRaises(ValueError):
            p.TrustRecord(EXE, [])
        with self.assertRaises(ValueError):
            p.TrustRecord(EXE, ())

    def test_no_private_fields_in_reason(self):
        result = self.decide(model_id=p.ModelId("private-demo:9b", DIGEST))
        self.assertFalse(result.allowed)
        self.assertNotIn("private-demo", repr(result))
        self.assertNotIn(DIGEST, repr(result))

    def test_stale_or_inverted_interval(self):
        for start, end in ((10, 10), (18, 10), (-1, 20), (10, None)):
            snapshot = replace(self.snapshot, checked_ns=start, expires_ns=end)
            self.assertFalse(self.decide(snapshot).allowed)
