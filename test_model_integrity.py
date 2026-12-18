"""Synthetic tiny blobs in the guarded test workspace only."""
import isolated_test_env
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ultron_next import inference_privacy as p
from ultron_next import model_integrity as mi


def encode(obj):
    return json.dumps(obj, separators=(",", ":")).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=isolated_test_env.ROOT))
        self.root = Path(folder) / "models"
        self.blobs = self.root / "blobs"
        self.blobs.mkdir(parents=True)
        self.weight = self.put(mi.WEIGHT, b"synthetic weights")
        self.named = dict(schemaVersion=2, mediaType=mi.MANIFEST, runner="llamacpp", format="gguf",
                          config=self.put(mi.CONFIG, encode({"model_format": "gguf"})),
                          layers=[self.weight, self.put("application/vnd.ollama.image.template",
                                                        b"synthetic template")])
        self.selected = sha(encode(self.named))
        self.weight_path = self.blobs / self.weight["digest"].replace(":", "-")

    def put(self, media, data):
        (self.blobs / ("sha256-" + sha(data))).write_bytes(data)
        return dict(digest="sha256:" + sha(data), size=len(data), mediaType=media)

    def anchor(self, mutate=None):
        # A compatibility manifest references the runnable and a platform list.
        outer = deepcopy(self.named)
        child = self.put(mi.MANIFEST, encode(self.named))
        entries = [dict(mediaType=mi.MANIFEST, runner="llamacpp", format="gguf", digest=child["digest"]),
                   dict(mediaType=mi.MANIFEST, runner="mlx", format="safetensors", digest="sha256:"+"c"*64)]
        if mutate:
            mutate(entries)
        index = dict(schemaVersion=2, mediaType=mi.INDEX, manifests=entries)
        outer["layers"].extend([self.put(mi.INDEX, encode(index)), child])
        return encode(outer)

    def verify(self, data):
        return mi.verified_digest(self.root, data, self.selected)

    def reject_even_if_pinned(self, obj):
        raw = encode(obj)
        self.assertIsNone(mi.verified_digest(self.root, raw, sha(raw)))

    def test_direct(self):
        self.assertEqual(self.verify(encode(self.named)), self.selected)

    def test_compatible_reference(self):
        raw = self.anchor()
        self.assertNotEqual(sha(raw), self.selected)
        self.assertEqual(self.verify(raw), self.selected)

    def test_plain_manifest(self):
        self.named.pop("runner")
        self.named.pop("format")
        data = encode(self.named)
        self.assertEqual(mi.verified_digest(self.root, data, sha(data)), sha(data))

    def test_wrong_manifest_hash(self):
        self.assertIsNone(self.verify(encode(self.named) + b" "))

    def test_missing_weight(self):
        raw = self.anchor()
        self.weight_path.unlink()
        self.assertIsNone(self.verify(raw))

    def test_incorrect_size(self):
        self.weight_path.write_bytes(b"short")
        self.assertIsNone(self.verify(encode(self.named)))

    def test_same_length_corruption(self):
        self.weight_path.write_bytes(b"x" * self.weight["size"])
        self.assertIsNone(self.verify(encode(self.named)))

    def test_invalid_size_types(self):
        for size in (False, True, 0, -1, 1.0, "1"):
            self.weight["size"] = size
            self.reject_even_if_pinned(self.named)

    def test_missing_or_duplicate_model_layer(self):
        for layers in ([], [self.weight, self.weight], [self.weight, self.put(mi.WEIGHT, b"other")]):
            self.reject_even_if_pinned(dict(self.named, layers=layers))

    def test_malformed_document(self):
        for data in (b"[]", b"{", b'{"layers":[],"layers":[]}', b"null", b"\xff"):
            self.assertIsNone(mi.verified_digest(self.root, data, sha(data)))

    def test_unexpected_fields_or_version(self):
        for change in (dict(schemaVersion=True), dict(schemaVersion=3), dict(remote_host="demo"),
                       dict(runner="other"), dict(format="other"), dict(layers=None)):
            self.reject_even_if_pinned(dict(self.named, **change))

    def test_remote_config(self):
        for key in ("remote_model", "remote_host"):
            config = self.put(mi.CONFIG, encode({"model_format": "gguf", key: "example.invalid"}))
            self.reject_even_if_pinned(dict(self.named, config=config))

    def test_bad_paths_never_reach_filesystem(self):
        for value in ("../outside", "sha256:../../outside", "sha256:C:\\outside", "sha256:/etc",
                      "sha256:" + "0"*64 + "/../outside", "sha256:" + "z"*64):
            self.weight["digest"] = value
            with patch.object(mi, "_blob", side_effect=AssertionError):
                self.reject_even_if_pinned(self.named)

    def test_resolved_blob_outside_root(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        other = outside / self.weight_path.name
        other.write_bytes(self.weight_path.read_bytes())
        original = Path.resolve

        def redirected(path, **kwargs):
            return other if path == self.weight_path else original(path, **kwargs)

        with patch.object(Path, "resolve", redirected):
            self.assertIsNone(self.verify(encode(self.named)))

    def test_unexpected_path_field(self):
        self.weight["path"] = "../outside"
        self.reject_even_if_pinned(self.named)

    def test_ambiguous_runner(self):
        data = self.anchor(lambda entries: entries[1].update(runner="llamacpp", format="gguf"))
        self.assertIsNone(self.verify(data))

    def test_wrong_selected_reference(self):
        data = self.anchor(lambda entries: entries[0].update(digest="sha256:" + "e"*64))
        self.assertIsNone(self.verify(data))

    def test_wrong_child_or_index_bytes(self):
        for pos in (-1, -2):
            raw = self.anchor()
            descriptor = json.loads(raw)["layers"][pos]
            path = self.blobs / descriptor["digest"].replace(":", "-")
            path.write_bytes(b"x" * descriptor["size"])
            self.assertIsNone(self.verify(raw))

    def test_inconsistent_outer_layers(self):
        obj = json.loads(self.anchor())
        obj["layers"].pop(1)
        self.assertIsNone(self.verify(encode(obj)))

    def test_missing_reference(self):
        obj = json.loads(self.anchor())
        obj["layers"].pop()
        self.assertIsNone(self.verify(encode(obj)))

    def test_approved_artifacts_to_decision(self):
        identity = p.ModelId("example:9b", self.selected)
        runtime = p.RuntimeId(100, 10, "a" * 64)
        trust = p.TrustRecord(runtime.executable_sha256, (identity,))
        raw = self.anchor()
        for expected in (True, False):
            evidence = p.ModelEvidence(identity, frozenset({"completion"}), False, self.verify(raw))
            check = p.Verification(p.RuntimeEvidence(runtime, True, True), evidence, 1, 5, 0)
            result = p.evaluate(check, trust, operation="planning", runtime_id=runtime,
                                model_id=identity, now_ns=2, generation=0)
            self.assertIs(result.allowed, expected)
            if expected:
                self.weight_path.write_bytes(b"altered")

    def test_redirected_blob_directory(self):
        original = Path.lstat

        def redirected(path):
            meta = original(path)
            if path == self.blobs:
                from types import SimpleNamespace
                import stat
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            return meta

        with patch.object(Path, "lstat", redirected):
            self.assertIsNone(self.verify(encode(self.named)))

    def test_unknown_config_format(self):
        bad = self.put(mi.CONFIG, encode({"model_format": "unknown"}))
        self.reject_even_if_pinned(dict(self.named, config=bad))

    def test_unapproved_root(self):
        self.assertIsNone(mi.verified_digest(Path("relative"), encode(self.named), self.selected))

    def add_source_labels(self):
        self.weight["from"] = "model.gguf"
        projector = self.put("application/vnd.ollama.image.projector", b"synthetic projector")
        projector["from"] = "mmproj.gguf"
        self.named["layers"].insert(0, projector)
        self.selected = sha(encode(self.named))

    def test_source_labels_in_direct_and_compatibility_manifests(self):
        self.add_source_labels()
        self.assertEqual(self.verify(encode(self.named)), self.selected)
        self.assertEqual(self.verify(self.anchor()), self.selected)

    def test_weight_source_without_projector(self):
        self.weight["from"] = "model.gguf"
        raw = encode(self.named)
        self.assertEqual(mi.verified_digest(self.root, raw, sha(raw)), sha(raw))

    def test_source_labels_are_specific_to_layer_type(self):
        self.add_source_labels()
        for index, wrong in ((0, "model.gguf"), (1, "mmproj.gguf"), (2, "model.gguf")):
            with self.subTest(index=index):
                obj = deepcopy(self.named)
                obj["layers"][index]["from"] = wrong
                self.reject_even_if_pinned(obj)
        self.named["config"]["from"] = "model.gguf"
        self.reject_even_if_pinned(self.named)

    def test_source_forbidden_on_index_and_child_descriptors(self):
        for index in (-1, -2):
            obj = json.loads(self.anchor())
            obj["layers"][index]["from"] = "model.gguf"
            self.assertIsNone(self.verify(encode(obj)))

    def test_invalid_source_rejected_before_file_access(self):
        for value in (None, False, 1, [], {}, "", " model.gguf", "model.gguf\n",
                      "other.gguf", "../model.gguf", r"C:\model.gguf",
                      "https://example.invalid/model.gguf", "example:cloud"):
            self.weight["from"] = value
            with self.subTest(value=value), patch.object(mi, "_blob", side_effect=AssertionError):
                self.reject_even_if_pinned(self.named)

    def test_source_does_not_relax_descriptor_fields(self):
        self.weight["from"] = "model.gguf"
        for field in ("mediaType", "digest", "size"):
            obj = deepcopy(self.named)
            del obj["layers"][0][field]
            self.reject_even_if_pinned(obj)
        self.weight["extra"] = True
        self.reject_even_if_pinned(self.named)

    def test_source_cannot_replace_digest_or_weight(self):
        old_digest = self.selected
        self.add_source_labels()
        raw = self.anchor()
        self.assertIsNone(mi.verified_digest(self.root, raw, old_digest))
        (self.root / "model.gguf").write_bytes(self.weight_path.read_bytes())
        self.weight_path.write_bytes(b"x" * self.weight["size"])
        self.assertIsNone(self.verify(raw))
        self.weight_path.unlink()
        self.assertIsNone(self.verify(raw))

    def test_source_must_match_selected_child(self):
        self.add_source_labels()
        obj = json.loads(self.anchor())
        del obj["layers"][1]["from"]
        self.assertIsNone(self.verify(encode(obj)))
