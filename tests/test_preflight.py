"""Offline tests. Jev is always stubbed; no network access is attempted."""

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from jev_preflight import checker, cli, config, jev_client, manifest, routing
from jev_preflight.jev_client import JevClient, JevError, JevUnavailable, ReplayClient

# Never let a locally edited root .env reach a test: point the default at a
# path that does not exist unless a test sets it explicitly.
NO_ENV_FILE = os.path.join(tempfile.gettempdir(), "jev-preflight-tests-no-such.env")

JEV_CFG = dict(config.DEFAULTS["jev"])
COMPLETENESS = config.DEFAULTS["completeness"]


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


class StubJev:
    """Records calls; answers from a dict, or raises a given exception."""

    kind = "stub"
    model = "jev-1.16.0"

    def __init__(self, answers=None, exc=None):
        self.answers = answers or {}
        self.exc = exc
        self.calls = []

    def ask(self, state, questions):
        self.calls.append((state, questions))
        if self.exc:
            raise self.exc
        return {q: self.answers[q] for q in questions}


class Workspace:
    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def write(self, rel, data: bytes):
        path = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return md5(data)

    def cleanup(self):
        self._tmp.cleanup()


def task_with(entries, extra=""):
    lines = ["Process `inputs/a.txt` and `inputs/b.txt`.", extra, "INPUTS v1"]
    lines += [f"- {p} md5={h}" + (f" as={a}" if a else "") for p, h, a in entries]
    lines.append("END INPUTS")
    return "\n".join(lines) + "\n"


class DeterministicTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.ha = self.ws.write("inputs/a.txt", b"alpha\n")
        self.hb = self.ws.write("inputs/b.txt", b"beta\n")

    def tearDown(self):
        self.ws.cleanup()

    def check(self, text):
        return checker.run_deterministic(text, text, self.ws.dir, COMPLETENESS)

    def codes(self, findings):
        return [f["code"] for f in findings]

    def test_complete_set_passes(self):
        inputs, findings, _ = self.check(task_with(
            [("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None)]))
        self.assertEqual(findings, [])
        self.assertTrue(all(i["status"] == "ok" for i in inputs))

    def test_hash_mismatch_flagged(self):
        _, findings, _ = self.check(task_with(
            [("inputs/a.txt", "0" * 32, None), ("inputs/b.txt", self.hb, None)]))
        self.assertEqual(self.codes(findings), ["HASH_MISMATCH"])
        self.assertEqual(findings[0]["kind"], checker.DETERMINISTIC)

    def test_missing_file_flagged(self):
        os.remove(os.path.join(self.ws.dir, "inputs/b.txt"))
        _, findings, _ = self.check(task_with(
            [("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None)]))
        self.assertEqual(self.codes(findings), ["MISSING_FILE"])

    def test_sha256_supported(self):
        h = hashlib.sha256(b"alpha\n").hexdigest()
        text = "Use `inputs/a.txt`.\nINPUTS v1\n- inputs/a.txt sha256=" + h + "\nEND INPUTS\n"
        _, findings, _ = self.check(text)
        self.assertEqual(findings, [])

    def test_duplicate_basename_flagged_and_alias_fixes_it(self):
        hc = self.ws.write("other/a.txt", b"gamma\n")
        text = task_with([("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None),
                          ("other/a.txt", hc, None)])
        self.assertIn("DUPLICATE_NAME", self.codes(self.check(text)[1]))
        text = task_with([("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None),
                          ("other/a.txt", hc, "a-other.txt")])
        self.assertNotIn("DUPLICATE_NAME", self.codes(self.check(text)[1]))

    def test_referenced_but_undeclared_flagged(self):
        text = task_with([("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None)],
                         extra="Then run helpers.py on the result.")
        findings = self.check(text)[1]
        self.assertEqual(self.codes(findings), ["REFERENCED_UNDECLARED"])
        self.assertEqual(findings[0]["input"], "helpers.py")
        self.assertEqual(findings[0]["kind"], checker.ADVISORY)
        report = checker.build_report("t", [], findings, {}, [], None)
        self.assertEqual(report["deterministic_verdict"], "PASS")
        self.assertEqual(report["flag_sources"], ["advisory"])
        self.assertEqual(report["exit_code"], checker.EXIT_ADVISORY)

    def test_outputs_and_ignore_suppress_reference_flags(self):
        extra = "Write `out/summary.json`. See notes.md for context."
        text = task_with([("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None)],
                         extra=extra) + "OUTPUTS v1\n- summary.json\nEND OUTPUTS\n"
        comp = dict(COMPLETENESS, ignore_references=["notes.md"])
        findings = checker.run_deterministic(text, text, self.ws.dir, comp)[1]
        self.assertEqual(findings, [])

    def test_dotted_identifiers_are_not_references(self):
        text = task_with([("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None)],
                         extra="Set `jev.model`, call `df.groupby`, see `docs/guide.md`.")
        findings = self.check(text)[1]
        self.assertEqual([f["input"] for f in findings], ["docs/guide.md"])

    def test_urls_are_not_references(self):
        text = task_with([("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None)],
                         extra="Background: https://example.org/docs/guide.md")
        self.assertEqual(self.check(text)[1], [])

    def test_required_substrate_missing_flagged(self):
        text = task_with([("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None)])
        text += "REQUIRES v1\n- a.txt\n- runtime.toml\nEND REQUIRES\n"
        findings = self.check(text)[1]
        self.assertEqual(self.codes(findings), ["REQUIRED_UNDECLARED"])
        self.assertEqual(findings[0]["input"], "runtime.toml")

    def test_missing_block_and_malformed_line(self):
        self.assertEqual(self.codes(self.check("no manifest here\n")[1]), ["MANIFEST_MISSING"])
        text = "INPUTS v1\n- inputs/a.txt md5=" + self.ha + "\n- broken line\nEND INPUTS\n"
        self.assertIn("MANIFEST_MALFORMED", self.codes(self.check(text)[1]))

    def test_report_echoes_declared_paths_only(self):
        inputs, _, _ = self.check(task_with(
            [("inputs/a.txt", self.ha, None), ("inputs/b.txt", self.hb, None)]))
        for row in inputs:
            self.assertFalse(os.path.isabs(row["path"]))
            self.assertNotIn(self.ws.dir, json.dumps(row))


class SecondLookTests(unittest.TestCase):
    def setUp(self):
        self.m = manifest.parse("INPUTS v1\n- x.txt md5=" + "0" * 32 + "\nEND INPUTS\n")

    def test_low_score_is_advisory_flag_and_does_not_fail(self):
        stub = StubJev({"inputs_complete": {"noul": 0.2}})
        section, adv = checker.second_look(stub, "task", self.m, JEV_CFG, None)
        self.assertEqual(section["verdict"], "FLAG")
        self.assertEqual([f["kind"] for f in adv], [checker.ADVISORY])
        report = checker.build_report("t", [], [], section, adv, None)
        self.assertEqual(report["verdict"], "FLAG")
        self.assertEqual(report["flag_sources"], ["advisory"])
        self.assertEqual(report["exit_code"], 3)

    def test_high_score_passes(self):
        stub = StubJev({"inputs_complete": {"noul": 0.9}})
        section, adv = checker.second_look(stub, "task", self.m, JEV_CFG, None)
        self.assertEqual((section["verdict"], adv), ("PASS", []))

    def test_threshold_is_configurable(self):
        stub = StubJev({"inputs_complete": {"noul": 0.6}})
        section, adv = checker.second_look(stub, "task", self.m,
                                           dict(JEV_CFG, inputs_complete_threshold=0.7), None)
        self.assertEqual(section["verdict"], "FLAG")

    def test_no_client_is_skipped_not_flagged(self):
        section, adv = checker.second_look(None, "task", self.m, JEV_CFG, "TYPESAFE_API_KEY is not set")
        self.assertEqual((section["status"], section["verdict"], adv), ("skipped", None, []))

    def test_jev_error_is_skipped_not_flagged(self):
        stub = StubJev(exc=JevError("HTTP 503"))
        section, adv = checker.second_look(stub, "task", self.m, JEV_CFG, None)
        self.assertEqual((section["status"], adv), ("skipped", []))


class ExitCodeTests(unittest.TestCase):
    DET = {"kind": checker.DETERMINISTIC, "code": "MISSING_FILE", "message": "m"}
    ADV = {"kind": checker.ADVISORY, "code": "REFERENCED_UNDECLARED", "message": "m"}

    def test_exit_code_table(self):
        cases = (([], [], 0, "PASS"), ([self.ADV], [], 3, "FLAG"), ([], [self.ADV], 3, "FLAG"),
                 ([self.DET], [], 1, "FLAG"), ([self.DET, self.ADV], [self.ADV], 1, "FLAG"))
        for check_f, adv_f, rc, verdict in cases:
            r = checker.build_report("t", [], check_f, {}, adv_f, None)
            self.assertEqual((r["exit_code"], r["verdict"]), (rc, verdict), (check_f, adv_f))
        self.assertEqual(r["flag_sources"], ["deterministic", "advisory"])
        self.assertEqual([f["kind"] for f in r["findings"]],
                         ["deterministic", "advisory", "advisory"])


class ClientTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(jev_client, "DEFAULT_ENV_FILE", NO_ENV_FILE)
        p.start()
        self.addCleanup(p.stop)

    def write_env(self, d, value):
        p = os.path.join(d, ".env")
        with open(p, "w") as fh:
            fh.write(f"TYPESAFE_API_KEY={value}\n")
        return p

    def test_no_key_means_unavailable(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(JevUnavailable):
                JevClient.from_config(JEV_CFG)

    def test_placeholder_in_env_file_counts_as_no_key(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write_env(d, jev_client.PLACEHOLDER_KEY)
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(JevUnavailable):
                    JevClient.from_config(JEV_CFG, env_file=p)
                # the default env file is used when none is given
                with mock.patch.object(jev_client, "DEFAULT_ENV_FILE", p):
                    with self.assertRaises(JevUnavailable):
                        JevClient.from_config(JEV_CFG)

    def test_placeholder_in_environment_counts_as_no_key(self):
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": jev_client.PLACEHOLDER_KEY},
                             clear=True):
            with self.assertRaises(JevUnavailable):
                JevClient.from_config(JEV_CFG)

    def test_dummy_key_in_default_env_file_is_configured(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            p = self.write_env(d, "dummy-not-a-real-key")
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(jev_client, "DEFAULT_ENV_FILE", p):
                c = JevClient.from_config(JEV_CFG, transport=lambda *a: calls.append(a) or {})
        self.assertEqual(c._api_key, "dummy-not-a-real-key")
        self.assertEqual(calls, [])  # configured, but nothing was sent

    def test_environment_variable_overrides_env_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write_env(d, "from-file")
            with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "from-environment"}, clear=True):
                c = JevClient.from_config(JEV_CFG, env_file=p, transport=lambda *a: {})
        self.assertEqual(c._api_key, "from-environment")

    def test_key_from_env_used_and_never_in_repr(self):
        seen = {}

        def transport(url, headers, body, timeout):
            seen["auth"] = headers.get("Authorization")
            seen["body"] = json.loads(body)
            return {"answers": {"inputs_complete": {"noul": 0.5}}}

        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "test-not-a-real-key"}, clear=True):
            c = JevClient.from_config(JEV_CFG, transport=transport)
        self.assertNotIn("test-not-a-real-key", repr(c))
        c.ask("state", checker.INPUTS_COMPLETE_QUESTION)
        self.assertIn("test-not-a-real-key", seen["auth"])
        self.assertEqual(seen["body"]["model"], "jev-1.16.0")

    def test_env_file_read_only_for_configured_var(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "local.env")
            with open(p, "w") as fh:
                fh.write("OTHER=1\nexport TYPESAFE_API_KEY='from-file'\n")
            with mock.patch.dict(os.environ, {}, clear=True):
                c = JevClient.from_config(JEV_CFG, env_file=p, transport=lambda *a: {})
                self.assertNotIn("OTHER", os.environ)
            self.assertEqual(c._api_key, "from-file")

    def test_non_https_endpoint_refused(self):
        with self.assertRaises(JevUnavailable):
            JevClient("k", endpoint="http://insecure.invalid")


class RoutingTests(unittest.TestCase):
    TWO = {"orchestrators": [{"name": "fast", "notes": "short scripted jobs"},
                             {"name": "deep", "notes": "long multi-step analysis"}]}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmp.name, "routing.jsonl")
        self.logref = {"label": "routing.jsonl", "resolved": self.log}

    def tearDown(self):
        self.tmp.cleanup()

    def test_inert_with_fewer_than_two(self):
        for cfg in ({}, None, {"orchestrators": []},
                    {"orchestrators": [{"name": "only", "notes": "x"}]},
                    {"orchestrators": [{"bad": "entry"}]}):
            stub = StubJev({"route": {"choice": "only"}})
            self.assertIsNone(routing.route("t", "task", "", cfg, stub, self.logref))
            self.assertEqual(stub.calls, [])
            self.assertFalse(os.path.exists(self.log))

    def test_recommends_with_two_or_more(self):
        stub = StubJev({"route": {"choice": "deep", "confidence": 0.8,
                                  "probabilities": {"deep": 0.8, "fast": 0.2}}})
        res = routing.route("t", "task", "", self.TWO, stub, self.logref)
        self.assertEqual(res["status"], "recommended")
        self.assertEqual(res["recommendation"], "deep")
        q = stub.calls[0][1]["route"]
        self.assertEqual(q["type"], "choice")
        self.assertEqual(set(q["criteria"]), {"fast", "deep"})
        with open(self.log) as fh:
            entry = json.loads(fh.readline())
        self.assertEqual(entry["recommendation"], "deep")
        self.assertIn("long multi-step analysis", entry["rationale"])

    def test_unknown_choice_not_logged(self):
        stub = StubJev({"route": {"choice": "nobody"}})
        res = routing.route("t", "task", "", self.TWO, stub, self.logref)
        self.assertEqual(res["status"], "skipped")
        self.assertFalse(os.path.exists(self.log))

    def test_unwritable_log_is_skipped_not_crash(self):
        stub = StubJev({"route": {"choice": "deep", "confidence": 0.8}})
        bad = {"label": "missing-dir/routing.jsonl",
               "resolved": os.path.join(self.tmp.name, "missing-dir", "routing.jsonl")}
        res = routing.route("t", "task", "", self.TWO, stub, bad)
        self.assertEqual(res["status"], "skipped")
        self.assertIn("not writable", res["reason"])

    def test_bad_config_with_two_entries_raises(self):
        with self.assertRaises(routing.RoutingConfigError):
            routing.active_orchestrators({"orchestrators": [{"name": "a", "notes": "x"},
                                                            {"name": "a", "notes": "y"}]})


class CliTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        h = self.ws.write("in/data.csv", b"a,b\n1,2\n")
        self.task = os.path.join(self.ws.dir, "task.md")
        with open(self.task, "w") as fh:
            fh.write("Summarise `in/data.csv`.\nINPUTS v1\n- in/data.csv md5=" + h + "\nEND INPUTS\n")

    def tearDown(self):
        self.ws.cleanup()

    def run_cli(self, *argv, env_file=NO_ENV_FILE):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(jev_client, "DEFAULT_ENV_FILE", env_file):
            rc = cli.main(list(argv))
        return rc, buf.getvalue()

    def write_env(self, value):
        p = os.path.join(self.ws.dir, ".env")
        with open(p, "w") as fh:
            fh.write(f"TYPESAFE_API_KEY={value}\n")
        return p

    def test_placeholder_env_file_skips_second_look(self):
        p = self.write_env(jev_client.PLACEHOLDER_KEY)
        rc, out = self.run_cli("check", self.task, "--format", "json", env_file=p)
        report = json.loads(out)
        self.assertEqual((rc, report["verdict"]), (0, "PASS"))
        self.assertEqual(report["second_look"]["status"], "skipped")
        self.assertIn("placeholder", report["second_look"]["reason"])

    def test_dummy_key_in_env_file_runs_second_look_without_network(self):
        p = self.write_env("dummy-not-a-real-key")
        sent = []

        def fake_transport(url, headers, body, timeout):
            sent.append(headers["Authorization"])
            return {"answers": {"inputs_complete": {"noul": 0.9}}}

        with mock.patch.object(jev_client, "_urllib_transport", fake_transport):
            rc, out = self.run_cli("check", self.task, "--format", "json", env_file=p)
        report = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual((report["second_look"]["status"], report["second_look"]["client"]),
                         ("ran", "live"))
        self.assertEqual(sent, ["Bearer dummy-not-a-real-key"])
        self.assertNotIn("dummy-not-a-real-key", out)

    def test_env_file_in_config_resolves_against_config_dir(self):
        self.write_env("dummy-not-a-real-key")
        cfg = os.path.join(self.ws.dir, "cfg.json")
        with open(cfg, "w") as fh:
            json.dump({"jev": {"env_file": ".env"}}, fh)
        with mock.patch.object(jev_client, "_urllib_transport",
                               lambda *a: {"answers": {"inputs_complete": {"noul": 0.9}}}):
            rc, out = self.run_cli("check", self.task, "--config", cfg, "--format", "json")
        self.assertEqual(json.loads(out)["second_look"]["status"], "ran")

    def test_referenced_undeclared_only_exit_code_3(self):
        with open(self.task, "a") as fh:
            fh.write("Then run helpers.py on the result.\n")
        rc, out = self.run_cli("check", self.task, "--no-jev")
        self.assertEqual(rc, 3)
        self.assertIn("[advisory] REFERENCED_UNDECLARED", out)
        self.assertIn("Exit code: 3", out)

    def test_pass_without_key_skips_second_look(self):
        rc, out = self.run_cli("check", self.task, "--format", "json")
        report = json.loads(out)
        self.assertEqual((rc, report["verdict"]), (0, "PASS"))
        self.assertEqual(report["second_look"]["status"], "skipped")

    def test_missing_input_exit_code_1(self):
        os.remove(os.path.join(self.ws.dir, "in/data.csv"))
        rc, out = self.run_cli("check", self.task, "--no-jev")
        self.assertEqual(rc, 1)
        self.assertIn("MISSING_FILE", out)

    def test_replay_and_routing_end_to_end(self):
        replay = os.path.join(self.ws.dir, "answers.json")
        with open(replay, "w") as fh:
            json.dump({"answers": {"inputs_complete": {"noul": 0.3},
                                   "route": {"choice": "fast", "confidence": 0.7}}}, fh)
        cfg = os.path.join(self.ws.dir, "cfg.json")
        with open(cfg, "w") as fh:
            json.dump({"routing": dict(RoutingTests.TWO, log_path="route.jsonl")}, fh)
        rc, out = self.run_cli("check", self.task, "--config", cfg, "--jev-replay", replay,
                               "--format", "json")
        report = json.loads(out)
        self.assertEqual(rc, 3)  # advisory flag only: distinct code, does not fail
        self.assertEqual(report["flag_sources"], ["advisory"])
        self.assertEqual(report["routing"]["recommendation"], "fast")
        self.assertTrue(os.path.exists(os.path.join(self.ws.dir, "route.jsonl")))

    def test_unwritable_json_out_exit_code_2(self):
        out = os.path.join(self.ws.dir, "no-such-dir", "v.json")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc, _ = self.run_cli("check", self.task, "--no-jev", "--json-out", out)
        self.assertEqual(rc, 2)

    def test_bad_config_exit_code_2(self):
        cfg = os.path.join(self.ws.dir, "cfg.json")
        with open(cfg, "w") as fh:
            fh.write("{not json")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc, _ = self.run_cli("check", self.task, "--config", cfg)
        self.assertEqual(rc, 2)


class FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WireFormatTests(unittest.TestCase):
    """Request/response mapping against the documented TypeSafe wire shape.
    urlopen is replaced by a fake; nothing is sent anywhere."""

    KEY = "wire-test-not-a-real-key"
    NOUL = {"looks_done": {"type": "noul", "instructions": "The draft reads as finished"}}
    CHOICE = {"lane": {"type": "choice", "instructions": "Which lane fits this job",
                       "criteria": {"north": "batch data work", "south": "writing work"}}}
    SCORE = {"coverage": {"type": "score", "instructions": "How well the change is tested",
                          "criteria": ["no tests", "some tests", "thorough tests"]}}

    def setUp(self):
        p = mock.patch.object(jev_client, "DEFAULT_ENV_FILE", NO_ENV_FILE)
        p.start()
        self.addCleanup(p.stop)

    def live_call(self, questions, reply):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            return FakeResponse(json.dumps(reply).encode("utf-8"))

        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": self.KEY}, clear=True):
            client = JevClient.from_config(JEV_CFG)
        with mock.patch.object(jev_client.urllib.request, "urlopen", fake_urlopen):
            answers = client.ask("state text", questions)
        self.assertEqual(len(seen), 1)
        return seen[0], answers

    def assert_request(self, req, questions):
        self.assertEqual(req.full_url, "https://api.typesafe.ai/v1/systemone")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer " + self.KEY)
        self.assertEqual(req.get_header("Content-type"), "application/json")
        body = json.loads(req.data)
        self.assertEqual(list(body), ["state", "model", "questions"])
        self.assertEqual(body["state"], "state text")
        self.assertEqual(body["model"], "jev-1.16.0")
        self.assertEqual(body["questions"], questions)

    def test_default_endpoint_in_sync(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "config.example.json")) as fh:
            example = json.load(fh)["jev"]["endpoint"]
        self.assertEqual(jev_client.DEFAULT_ENDPOINT, "https://api.typesafe.ai/v1/systemone")
        self.assertEqual(config.DEFAULTS["jev"]["endpoint"], jev_client.DEFAULT_ENDPOINT)
        self.assertEqual(example, jev_client.DEFAULT_ENDPOINT)

    def test_noul_request_and_response(self):
        req, answers = self.live_call(self.NOUL, {
            "model": "jev-x", "usage": {"input_tokens": 11, "output_tokens": 3},
            "answers": {"looks_done": {"type": "noul", "noul": 0.25}}})
        self.assert_request(req, self.NOUL)
        self.assertEqual(answers, {"looks_done": {"type": "noul", "noul": 0.25}})

    def test_choice_request_and_response(self):
        req, answers = self.live_call(self.CHOICE, {"answers": {"lane": {
            "type": "choice", "choice": "south", "confidence": 0.7,
            "probabilities": {"north": 0.3, "south": 0.7}}}})
        self.assert_request(req, self.CHOICE)
        self.assertEqual(answers["lane"], {"type": "choice", "choice": "south", "confidence": 0.7,
                                           "probabilities": {"north": 0.3, "south": 0.7}})

    def test_score_request_and_response(self):
        legend = {"0": "no tests", "1": "some tests", "2": "thorough tests"}
        req, answers = self.live_call(self.SCORE, {"answers": {"coverage": {
            "type": "score", "score": 1.0, "confidence": 0.6, "legend": legend,
            "probabilities": {"0": 0.2, "1": 0.6, "2": 0.2}}}})
        self.assert_request(req, self.SCORE)
        self.assertEqual(answers["coverage"]["score"], 1.0)
        self.assertEqual(answers["coverage"]["legend"], legend)
        self.assertEqual(answers["coverage"]["confidence"], 0.6)

    def test_request_sends_only_documented_fields(self):
        q = {"lane": dict(self.CHOICE["lane"], note="local only")}
        _, _, body = jev_client.to_wire_request("https://example.invalid/x", "m", "s", q, "k")
        self.assertEqual(json.loads(body)["questions"], self.CHOICE)
        self.assertIn("note", q["lane"])  # the caller's dict is not modified

    def test_unexpressible_question_is_jev_error(self):
        for q in ({"x": {"type": "rank", "instructions": "i"}},
                  {"x": {"type": "noul", "instructions": ""}},
                  {"x": {"type": "choice", "instructions": "i", "criteria": ["a"]}},
                  {"x": {"type": "score", "instructions": "i", "criteria": {"a": "b"}}},
                  {}):
            with self.assertRaises(JevError, msg=q):
                jev_client.to_wire_request("https://example.invalid/x", "m", "s", q, "k")

    def test_noul_confidence_is_not_read(self):
        answers = jev_client.from_wire_response(
            {"answers": {"looks_done": {"noul": 0.5, "confidence": 0.9}}}, self.NOUL)
        self.assertEqual(answers["looks_done"], {"type": "noul", "noul": 0.5})

    BAD_RESPONSES = (
        [], "text", None, {}, {"answers": []}, {"answers": {}},
        {"answers": {"inputs_complete": None}},
        {"answers": {"inputs_complete": {"noul": None}}},
        {"answers": {"inputs_complete": {"noul": "high"}}},
        {"answers": {"inputs_complete": {"noul": 1.5}}},
        {"answers": {"inputs_complete": {"noul": True}}},
        {"answers": {"inputs_complete": {"type": "score", "score": 1.0}}},
    )

    def test_malformed_responses_raise_jev_error(self):
        for bad in self.BAD_RESPONSES:
            with self.assertRaises(JevError, msg=bad):
                jev_client.from_wire_response(bad, checker.INPUTS_COMPLETE_QUESTION)
        for bad in ({"answers": {"lane": {"choice": ["south"]}}},
                    {"answers": {"lane": {"choice": "south", "confidence": "high"}}},
                    {"answers": {"lane": {"choice": "south", "probabilities": [0.1]}}}):
            with self.assertRaises(JevError, msg=bad):
                jev_client.from_wire_response(bad, self.CHOICE)
        for bad in ({"answers": {"coverage": {"score": "two"}}},
                    {"answers": {"coverage": {"score": -1}}}):
            with self.assertRaises(JevError, msg=bad):
                jev_client.from_wire_response(bad, self.SCORE)

    def test_malformed_response_is_skipped_not_flagged(self):
        m = manifest.parse("INPUTS v1\n- x.txt md5=" + "0" * 32 + "\nEND INPUTS\n")
        for bad in self.BAD_RESPONSES:
            client = JevClient(self.KEY, transport=lambda *a, _r=bad: _r)
            section, adv = checker.second_look(client, "task", m, JEV_CFG, None)
            self.assertEqual((section["status"], section["verdict"], adv),
                             ("skipped", None, []), bad)

    def test_malformed_route_answer_is_skipped_not_crash(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = {"label": "r.jsonl", "resolved": os.path.join(tmp.name, "r.jsonl")}
        for bad in ({"answers": {"route": {"choice": ["deep"]}}}, {"answers": {}}, []):
            client = JevClient(self.KEY, transport=lambda *a, _r=bad: _r)
            res = routing.route("t", "task", "", RoutingTests.TWO, client, log)
            self.assertEqual(res["status"], "skipped", bad)
        self.assertFalse(os.path.exists(log["resolved"]))

    def test_malformed_response_through_cli_is_skipped(self):
        ws = Workspace()
        self.addCleanup(ws.cleanup)
        h = ws.write("in/data.csv", b"x\n")
        task = os.path.join(ws.dir, "task.md")
        with open(task, "w") as fh:
            fh.write("Use `in/data.csv`.\nINPUTS v1\n- in/data.csv md5=" + h + "\nEND INPUTS\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
                mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": self.KEY}, clear=True), \
                mock.patch.object(jev_client, "_urllib_transport", lambda *a: ["not", "an", "object"]):
            rc = cli.main(["check", task, "--format", "json"])
        report = json.loads(buf.getvalue())
        self.assertEqual((rc, report["verdict"]), (0, "PASS"))
        self.assertEqual(report["second_look"]["status"], "skipped")
        self.assertNotIn(self.KEY, buf.getvalue())

    def test_replay_answers_are_parsed_like_live(self):
        client = ReplayClient({"inputs_complete": {"noul": 0.4, "confidence": 0.9}})
        self.assertEqual(client.ask("s", checker.INPUTS_COMPLETE_QUESTION),
                         {"inputs_complete": {"type": "noul", "noul": 0.4}})
        with self.assertRaises(JevError):
            ReplayClient({}).ask("s", checker.INPUTS_COMPLETE_QUESTION)


class ShippedExamplesTests(unittest.TestCase):
    """The bundled examples behave as documented (offline, replayed stub answers)."""

    ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples")

    def test_pass_and_flag_examples(self):
        for case, rc_expected in (("pass", 0), ("flag", 1)):
            task = os.path.join(self.ROOT, case, "task.md")
            replay = os.path.join(self.ROOT, case, "jev-answers.json")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), mock.patch.dict(os.environ, {}, clear=True):
                rc = cli.main(["check", task, "--jev-replay", replay])
            with open(os.path.join(self.ROOT, case, "expected-report.txt")) as fh:
                self.assertEqual(buf.getvalue().replace(self.ROOT, "examples"), fh.read(), case)
            self.assertEqual(rc, rc_expected, case)


class AdvisoryExitZeroTests(unittest.TestCase):
    """--advisory-exit-zero: an advisory-only FLAG exits 0; nothing else changes."""

    ROOT = ShippedExamplesTests.ROOT

    def ex(self, *parts):
        return os.path.join(self.ROOT, *parts)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(jev_client, "DEFAULT_ENV_FILE", NO_ENV_FILE):
            rc = cli.main(list(argv))
        return rc, out.getvalue()

    def both(self, *argv):
        return self.run_cli(*argv), self.run_cli(*argv, "--advisory-exit-zero")

    def test_advisory_only_exit_3_by_default_and_0_with_flag(self):
        argv = ("check", self.ex("pass", "task.md"),
                "--jev-replay", self.ex("flag", "jev-answers.json"), "--format", "json")
        (rc_off, out_off), (rc_on, out_on) = self.both(*argv)
        self.assertEqual((rc_off, rc_on), (3, 0))
        off, on = json.loads(out_off), json.loads(out_on)
        self.assertEqual((off["verdict"], off["flag_sources"]), ("FLAG", ["advisory"]))
        # Only the process exit code changes; the report is identical (no field differs).
        self.assertEqual(off, on)
        self.assertEqual(on["exit_code"], 3)
        self.assertEqual(out_off, out_on)

    def test_advisory_only_text_report(self):
        argv = ("check", self.ex("pass", "task.md"), "--jev-replay", self.ex("flag", "jev-answers.json"))
        (rc_off, out_off), (rc_on, out_on) = self.both(*argv)
        self.assertEqual((rc_off, rc_on), (3, 0))
        self.assertIn("VERDICT: FLAG", out_on)
        self.assertIn("Exit code: 3", out_on)  # the report still records 3
        self.assertEqual(out_off, out_on)

    def test_json_out_file_unchanged_by_flag(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paths = [os.path.join(tmp.name, n) for n in ("off.json", "on.json")]
        base = ("check", self.ex("pass", "task.md"), "--jev-replay", self.ex("flag", "jev-answers.json"))
        rc_off, _ = self.run_cli(*base, "--json-out", paths[0])
        rc_on, _ = self.run_cli(*base, "--json-out", paths[1], "--advisory-exit-zero")
        self.assertEqual((rc_off, rc_on), (3, 0))
        with open(paths[0], "rb") as a, open(paths[1], "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_deterministic_flag_still_exits_1(self):
        (rc_off, out_off), (rc_on, out_on) = self.both(
            "check", self.ex("flag", "task.md"), "--jev-replay", self.ex("flag", "jev-answers.json"),
            "--format", "json")
        self.assertEqual((rc_off, rc_on), (1, 1))
        self.assertEqual(json.loads(out_off), json.loads(out_on))

    def test_pass_and_error_exits_unchanged(self):
        (rc_off, out_off), (rc_on, out_on) = self.both(
            "check", self.ex("pass", "task.md"), "--jev-replay", self.ex("pass", "jev-answers.json"),
            "--format", "json")
        self.assertEqual((rc_off, rc_on), (0, 0))
        self.assertEqual(json.loads(out_off), json.loads(out_on))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = os.path.join(tmp.name, "cfg.json")
        with open(cfg, "w") as fh:
            fh.write("{not json")
        (rc_off, _), (rc_on, _) = self.both("check", self.ex("pass", "task.md"), "--config", cfg)
        self.assertEqual((rc_off, rc_on), (2, 2))

    def test_help_lists_flag(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            cli.main(["check", "--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("--advisory-exit-zero", buf.getvalue())


class ScoreBoundTests(unittest.TestCase):
    """A score is an index into the question's criteria: 0 to len(criteria) - 1."""

    KEY = WireFormatTests.KEY
    SCORE = WireFormatTests.SCORE  # three criteria: valid scores 0..2

    def setUp(self):
        p = mock.patch.object(jev_client, "DEFAULT_ENV_FILE", NO_ENV_FILE)
        p.start()
        self.addCleanup(p.stop)

    def parse(self, score):
        return jev_client.from_wire_response(
            {"answers": {"coverage": {"type": "score", "score": score}}}, self.SCORE)

    def test_max_index_accepted(self):
        self.assertEqual(self.parse(2)["coverage"]["score"], 2.0)
        self.assertEqual(self.parse(2.0)["coverage"]["score"], 2.0)
        self.assertEqual(self.parse(0)["coverage"]["score"], 0.0)

    def test_above_max_rejected(self):
        for bad in (3, 3.0, 2.0001, 10 ** 9, float("inf")):
            with self.assertRaises(JevError, msg=bad):
                self.parse(bad)

    def test_single_criterion_allows_only_zero(self):
        q = {"coverage": dict(self.SCORE["coverage"], criteria=["only level"])}
        ok = jev_client.from_wire_response({"answers": {"coverage": {"score": 0}}}, q)
        self.assertEqual(ok["coverage"]["score"], 0.0)
        with self.assertRaises(JevError):
            jev_client.from_wire_response({"answers": {"coverage": {"score": 1}}}, q)

    def test_live_and_replay_clients_reject_out_of_range(self):
        client = JevClient(self.KEY, transport=lambda *a: {
            "answers": {"coverage": {"type": "score", "score": 3.0}}})
        with self.assertRaises(JevError):
            client.ask("s", self.SCORE)
        with self.assertRaises(JevError):
            ReplayClient({"coverage": {"score": 3}}).ask("s", self.SCORE)
        self.assertEqual(ReplayClient({"coverage": {"score": 2}}).ask("s", self.SCORE)
                         ["coverage"]["score"], 2.0)

    def test_missing_criteria_rejected_not_widened(self):
        # A score question without a usable criteria list cannot be bounded:
        # every score answer to it is rejected, even an in-range-looking 0.
        for q in ({"type": "score", "instructions": "i"},
                  {"type": "score", "instructions": "i", "criteria": []},
                  {"type": "score", "instructions": "i", "criteria": {"a": "b"}}):
            for score in (0, 1, 99):
                with self.assertRaises(JevError, msg=(q, score)):
                    jev_client.from_wire_response({"answers": {"x": {"score": score}}}, {"x": q})
            with self.assertRaises(JevError, msg=q):
                ReplayClient({"x": {"score": 0}}).ask("s", {"x": q})

    def test_without_questions_answers_are_unvalidated(self):
        # from_wire_response(obj) with no questions is a raw pass-through
        # (used when loading a replay file); bounds apply when a client
        # later parses the answers against the questions it asked.
        raw = {"answers": {"coverage": {"score": 99}}}
        self.assertEqual(jev_client.from_wire_response(raw), {"coverage": {"score": 99}})

    def test_out_of_range_score_end_to_end_is_skipped(self):
        # No shipped check asks a score question, so the second-look question
        # is patched to a score question to drive the full CLI path.
        ws = Workspace()
        self.addCleanup(ws.cleanup)
        h = ws.write("in/data.csv", b"x\n")
        task = os.path.join(ws.dir, "task.md")
        with open(task, "w") as fh:
            fh.write("Use `in/data.csv`.\nINPUTS v1\n- in/data.csv md5=" + h + "\nEND INPUTS\n")
        q = {"inputs_complete": dict(self.SCORE["coverage"])}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
                mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": self.KEY}, clear=True), \
                mock.patch.object(checker, "INPUTS_COMPLETE_QUESTION", q), \
                mock.patch.object(jev_client, "_urllib_transport", lambda *a: {
                    "answers": {"inputs_complete": {"type": "score", "score": 7.0}}}):
            rc = cli.main(["check", task, "--format", "json"])
        report = json.loads(buf.getvalue())
        self.assertEqual((rc, report["verdict"], report["findings"]), (0, "PASS", []))
        sl = report["second_look"]
        self.assertEqual((sl["status"], sl["verdict"], sl["client"]), ("skipped", None, "live"))
        self.assertIn("Jev call failed", sl["reason"])
        self.assertIn("score", sl["reason"])
        self.assertNotIn(self.KEY, buf.getvalue())


if __name__ == "__main__":
    unittest.main()
