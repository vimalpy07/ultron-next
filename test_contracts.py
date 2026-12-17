"""Public contracts captured before the Phase 14.8A.2 extraction."""
import isolated_test_env

import json
import unittest

from pydantic import ValidationError

from test_core import Isolated
from ultron_next import api


NOTE = dict(scope="personal", text="Example", kind="fact")


class ContractTests(unittest.TestCase):
    def error(self, field, value, expected):
        with self.assertRaises(ValidationError) as caught:
            api.Note(**{**NOTE, field: value})
        errors = caught.exception.errors(include_input=False)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["loc"], (field,))
        self.assertEqual(errors[0]["type"], expected)
        return errors[0]["msg"]

    def test_forbid_extra(self):
        self.error("approved", True, "extra_forbidden")

    def test_trim_and_serialize(self):
        note = api.Note(scope=" personal ", text=" Example ", kind="fact")
        self.assertEqual(note.model_dump(), NOTE)
        self.assertEqual(note.model_dump_json(), json.dumps(NOTE, separators=(",", ":")))
        self.assertEqual(api.Note.model_validate_json(note.model_dump_json()), note)

    def test_scopes(self):
        for suffix in ("x", "a_0-", "z" * 40):
            scope = "project/" + suffix
            self.assertEqual(api.Correction(scope=scope, text="x").scope, scope)
        for scope in ("project/", "project/A", "project/../x", "project/" + "z" * 41):
            self.error("scope", scope, "string_pattern_mismatch")

    def test_text_lengths(self):
        for size in (1, 500):
            self.assertEqual(len(api.Correction(scope="personal", text="a"*size).text), size)
        for text in ("", "   "):
            self.error("text", text, "string_too_short")
        self.error("text", "x"*501, "string_too_long")

    def test_normalization_and_unsafe_text(self):
        for text in ("x\ny", "x\ty", "x\x00y", "PaSsCoDe sample", "private   key example",
                     "\uff30assword sample", "api-key example", "bearer synthetic", "token"):
            with self.subTest(text=text):
                self.assertEqual(self.error("text", text, "value_error"), "Value error, Unsafe text")

    def test_kinds(self):
        kinds = ["preference", "experience", "fact", "procedure", "goal", "intention", "unfinished"]
        self.assertEqual(api.Note.model_json_schema()["properties"]["kind"]["enum"], kinds)
        for kind in kinds:
            self.assertEqual(api.Note(**{**NOTE, "kind": kind}).kind, kind)
        self.error("kind", "discussion", "literal_error")

    def test_nested_entries(self):
        group = api.NoteGroup(entries=[NOTE]*8)
        self.assertEqual(group.model_dump(), {"entries": [NOTE]*8})
        for count in (0, 9):
            with self.assertRaises(ValidationError):
                api.NoteGroup(entries=[NOTE]*count)

    def test_defaults(self):
        self.assertEqual(api.Chat(provider="ollama", prompt="hello").model_dump(), {
            "provider":"ollama", "prompt":"hello", "scope":"personal", "language":"auto",
            "style":"balanced", "selection":None, "conversation_id":None,
            "remember_turn":False, "infer_context":False,
        })


class ContractApiTests(Isolated):
    def test_schema(self):
        paths = api.create_app(self.cfg).openapi()["paths"]
        self.assertEqual(len(paths), 25)
        self.assertEqual(sum(len(path) for path in paths.values()), 29)
        for path, method, model in [
            ("/v1/memories", "post", "Note"),
            ("/v1/memories/group", "post", "NoteGroup"),
            ("/v1/memories/{key}", "patch", "Correction"),
        ]:
            body = paths[path][method]["requestBody"]["content"]["application/json"]
            self.assertEqual(body["schema"]["$ref"], "#/components/schemas/" + model)

    def test_sanitized_rejections(self):
        client = self.client()
        value = "passcode synthetic-unsafe-marker"
        invalid = {**NOTE, "text":value}
        for method, url, body in [
            ("POST", "/v1/memories", invalid),
            ("POST", "/v1/memories/group", {"entries":[NOTE, invalid]}),
            ("PATCH", "/v1/memories/example", {"scope":"personal", "text":value}),
        ]:
            response = client.request(method, url, json=body)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json(), {"detail":"Invalid request fields."})
            self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(client.post("/v1/memories/search", json={"scope":"personal"}).json(), [])

    def test_scope_and_authorization(self):
        client = self.client()
        path = "/v1/memories/group"
        mixed = {"entries":[NOTE, {**NOTE, "scope":"project/test"}]}
        for headers, code in [({"Authorization":"invalid"},401), ({"Origin":"https://example.invalid"},403)]:
            self.assertEqual(client.post(path, json=mixed, headers=headers).status_code, code)
        response = client.post(path, json=mixed)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json(), {"detail":"Choose one notebook."})
