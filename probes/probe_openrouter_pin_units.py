#!/usr/bin/env python3
"""Hermetic provider-lock units: SDK stand-in only; no network or docker.

Removing the host fence makes test_host_identity fail; removing the model
fence makes test_model_identity fail. The real SDK boundary is deliberately
left to ops/check_openrouter_pin.sh, which uses only MockTransport.
"""
import ast
import contextlib
import copy
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parent / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — live house fenced before Hearth imports
import httpx

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "ops/letta_patches/hearth_openrouter_pin.py"
MODEL = "z-ai/glm-5.3"
CONFIG = MODEL + "=mistral"
LOCK = {"only": ["mistral"], "order": ["mistral"],
        "allow_fallbacks": False, "data_collection": "deny"}


def standin():
    sdk = types.ModuleType("openai")
    sdk.__version__ = "stand-in"
    base = types.ModuleType("openai._base_client")

    class BaseClient:
        def _build_request(self, options, *args, **kwargs):
            self.call = (options, args, kwargs)
            return options.request

    base.BaseClient = BaseClient
    sdk._base_client = base
    return sdk, base


def load(config=CONFIG, modules=None):
    sdk, base = modules if modules is not None else standin()
    spec = importlib.util.spec_from_file_location("pin_fixture", SOURCE)
    module = importlib.util.module_from_spec(spec)
    stderr = io.StringIO()
    env = {} if config is None else {"HEARTH_OPENROUTER_PINS": config}
    with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, {
            "openai": sdk, "openai._base_client": base}), contextlib.redirect_stderr(stderr):
        spec.loader.exec_module(module)
    return module, base, stderr.getvalue()


def options(body, host="https://openrouter.ai/api/v1/chat/completions", **kwargs):
    request = httpx.Request("POST", host, json=body, extensions={"fixture": True})
    return types.SimpleNamespace(request=request, json_data=body, extra_json=None, **kwargs)


class PinUnits(unittest.TestCase):
    def setUp(self):
        self.pin, self.base, self.stderr = load()

    def test_parse(self):
        for value in (None, "", " \t "):
            self.assertEqual(self.pin.parse_pins(value), ({}, set(), []))
        for value in (CONFIG, " Z-AI/GLM-5.3 = MISTRAL ", CONFIG + "," + CONFIG):
            self.assertEqual(self.pin.parse_pins(value), ({MODEL: "mistral"}, set(), []))
        self.assertEqual(self.pin.parse_pins("m=provider/slug-1")[0], {"m": "provider/slug-1"})
        for bad in ("broken", "=mistral", "x=bad_slug", "x=-bad", "x=a=b", "", "a b=m"):
            pins, refused, problems = self.pin.parse_pins(CONFIG + "," + bad)
            self.assertEqual(pins, {MODEL: "mistral"})
            self.assertFalse(refused)
            self.assertIn(repr(bad), problems[0])
            self.assertIn("bad-config", problems[0])
        pins, refused, problems = self.pin.parse_pins(CONFIG + "," + MODEL + "=other," + CONFIG + ",x=y")
        self.assertEqual(pins, {"x": "y"})
        self.assertEqual(refused, {MODEL})
        self.assertTrue(all("both dropped" in p and "REFUSED" in p for p in problems))

    def test_lock_and_no_mutation(self):
        for host in ("openrouter.ai", "api.openrouter.ai", "OPENROUTER.AI"):
            for model in (MODEL, " Z-AI/GLM-5.3 "):
                body = {"model": model, "messages": [], "reasoning": {"enabled": True}}
                saved = copy.deepcopy(body)
                locked = self.pin.lock_body(host, body, {MODEL: "mistral"})
                self.assertEqual(locked["provider"], LOCK)
                self.assertEqual(body, saved)
                self.assertIsNot(locked, body)
                self.assertEqual(self.pin.lock_body(host, locked, {MODEL: "mistral"}), locked)
        body = {"model": MODEL, "provider": {"ignore": ["fixture"], "only": ["wrong"]}}
        saved = copy.deepcopy(body)
        locked = self.pin.lock_body("openrouter.ai", body, {MODEL: "mistral"})
        self.assertEqual(locked["provider"], {"ignore": ["fixture"], **LOCK})
        self.assertEqual(body, saved)
        self.assertIsNot(locked["provider"], body["provider"])

    def test_host_identity(self):
        body = {"model": MODEL}
        for host in ("example.org", "openrouter.ai.evil.example", "notopenrouter.ai", "172.17.0.1"):
            self.assertIs(self.pin.lock_body(host, body, {MODEL: "mistral"}), body)
            self.assertEqual(body, {"model": MODEL})
            opts = options(body, "http://" + host + "/v1")
            self.assertIs(self.base.BaseClient()._build_request(opts), opts.request)

    def test_model_identity(self):
        for body in ({"model": "anthropic/claude-sonnet-5.5"}, {"model": MODEL + "-other"},
                     {"model": "openrouter/" + MODEL}, {}, {"model": None}, [], None, "fixture"):
            saved = copy.deepcopy(body)
            self.assertIs(self.pin.lock_body("openrouter.ai", body, {MODEL: "mistral"}), body)
            self.assertEqual(body, saved)
            opts = options(body)
            self.assertIs(self.base.BaseClient()._build_request(opts), opts.request)

    def test_host_fence_mutation_is_detected(self):
        tree = ast.parse(inspect.getsource(self.pin.lock_body))
        # Remove only the host guard, leaving the rest of the rule unchanged.
        tree.body[0].body = [node for node in tree.body[0].body
                             if not (isinstance(node, ast.If)
                                     and "_openrouter" in ast.unparse(node.test))]
        namespace = dict(self.pin.__dict__)
        exec(compile(tree, "host-fence-mutant", "exec"), namespace)
        with patch.object(self.pin, "lock_body", namespace["lock_body"]):
            with self.assertRaises(AssertionError):
                self.test_host_identity()

    def test_model_fence_mutation_is_detected(self):
        tree = ast.parse(inspect.getsource(self.pin.lock_body))
        tree.body[0].body = [node for node in tree.body[0].body
                             if not (isinstance(node, ast.If)
                                     and ast.unparse(node.test) == "model not in pins")]
        namespace = dict(self.pin.__dict__)
        exec(compile(tree, "model-fence-mutant", "exec"), namespace)
        with patch.object(self.pin, "lock_body", namespace["lock_body"]):
            # Without the fence the other model reaches pins[model] and errors.
            with self.assertRaises(KeyError):
                self.test_model_identity()

    def test_install_once_and_status(self):
        modules = standin()
        first, base, _ = load(modules=modules)
        wrapper = base.BaseClient._build_request
        second, _, _ = load(modules=modules)
        self.assertIs(base.BaseClient._build_request, wrapper)
        self.assertEqual(first.status(), second.status())
        self.assertEqual(first.status(), {"installed": True, "pins": {MODEL: "mistral"},
            "problems": [], "hook": "openai._base_client.BaseClient._build_request", "openai": "stand-in"})
        state = first.status()
        state["pins"].clear()
        state["problems"].append("fixture")
        self.assertFalse(first.status()["problems"])
        self.assertEqual(first.status()["pins"], {MODEL: "mistral"})
        self.assertEqual(self.stderr, "[hearth] OpenRouter provider lock: z-ai/glm-5.3 -> mistral\n")

    def test_final_body_and_retry(self):
        body = {"model": MODEL, "reasoning": {"enabled": True},
                "provider": {"ignore": ["fixture"]}}
        opts = options(body)
        opts.json_data = {"model": "other"}  # final extra_body model wins
        opts.extra_json = {"model": MODEL}
        client = self.base.BaseClient()
        for _ in range(2):
            request = client._build_request(opts, retries_taken=1)
            self.assertEqual(json.loads(request.content), {**body, "provider": {"ignore": ["fixture"], **LOCK}})
            self.assertEqual(json.loads(opts.request.content), body)
            self.assertEqual(request.extensions, opts.request.extensions)
            self.assertEqual(int(request.headers["content-length"]), len(request.content))
            self.assertEqual(client.call, (opts, (), {"retries_taken": 1}))

    def test_load_line_cannot_stop_startup(self):
        # A .pth import that raises stops the interpreter. The load line is
        # printed to stderr; a closed or broken stderr must not raise.
        class Broken(io.StringIO):
            def write(self, *_):
                raise ValueError("I/O operation on closed file")
        sdk, base = standin()
        spec = importlib.util.spec_from_file_location("pin_fixture_closed", SOURCE)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {"HEARTH_OPENROUTER_PINS": CONFIG}, clear=True), patch.dict(sys.modules, {
                "openai": sdk, "openai._base_client": base}), patch.object(sys, "stderr", Broken()):
            spec.loader.exec_module(module)           # must not raise
        self.assertTrue(module.status()["installed"])

    def test_fail_closed(self):
        opts = options({"model": MODEL, "provider": []})
        with self.assertRaises(self.pin.OpenRouterPinError):
            self.base.BaseClient()._build_request(opts)
        for request in (httpx.Request("POST", "https://openrouter.ai", content=b"bad-json"),
                        httpx.Request("POST", "https://openrouter.ai", stream=iter([b"fixture"])),
                        httpx.Request("POST", "https://openrouter.ai", json=[]),
                        httpx.Request("POST", "https://openrouter.ai", json={})):
            opts = options({"model": MODEL})
            opts.request = request
            with self.assertRaisesRegex(self.pin.OpenRouterPinError, "request refused"):
                self.base.BaseClient()._build_request(opts)
        with patch.object(self.pin, "lock_body", side_effect=ValueError("private fixture text")):
            with self.assertRaises(self.pin.OpenRouterPinError) as caught:
                self.base.BaseClient()._build_request(options({"model": MODEL}))
            self.assertNotIn("private", str(caught.exception))

    def test_non_pinned_internal_error_falls_through(self):
        opts = options({"model": "other"})
        with patch.object(self.pin, "lock_body", side_effect=ValueError("fixture")):
            self.assertIs(self.base.BaseClient()._build_request(opts), opts.request)
        opts.request = httpx.Request("POST", "https://openrouter.ai", content=b"bad-json")
        self.assertIs(self.base.BaseClient()._build_request(opts), opts.request)

    def test_partial_bad_config_and_conflict(self):
        pin, base, log = load(CONFIG + ",bad_entry")
        self.assertTrue(pin.status()["installed"])
        self.assertIn("bad-config", pin.status()["problems"][0])
        self.assertIn("bad_entry", log)
        self.assertEqual(json.loads(base.BaseClient()._build_request(options({"model": MODEL})).content)["provider"], LOCK)
        pin, base, log = load(CONFIG + "," + MODEL + "=other,x=y")
        self.assertTrue(pin.status()["installed"])
        self.assertEqual(pin.status()["pins"], {"x": "y"})
        self.assertIn("REFUSED", log)
        with self.assertRaises(pin.OpenRouterPinError):
            base.BaseClient()._build_request(options({"model": MODEL}))
        self.assertEqual(json.loads(base.BaseClient()._build_request(options({"model": "x"})).content)["provider"]["only"], ["y"])
        pin, base, _ = load(CONFIG + "," + MODEL + "=other")
        self.assertTrue(pin.status()["installed"])  # refusal hook even with zero valid pins
        with self.assertRaises(pin.OpenRouterPinError):
            base.BaseClient()._build_request(options({"model": MODEL}))

    def test_load_fail_open(self):
        for config in (None, "", " "):
            modules = standin()
            original = modules[1].BaseClient._build_request
            pin, base, _ = load(config, modules)
            self.assertIs(base.BaseClient._build_request, original)
            self.assertFalse(pin.status()["installed"])
            self.assertEqual(pin.status()["problems"], [])
        missing_attr = standin()
        del missing_attr[1].BaseClient._build_request
        for modules in ((None, None), missing_attr):
            pin, _, log = load(modules=modules)
            self.assertFalse(pin.status()["installed"])
            self.assertEqual(pin.status()["problems"], ["load-error: hook unavailable"])
            self.assertIn("NOT installed", log)
        pin, _, log = load("garbage,=,model=bad_slug")
        self.assertFalse(pin.status()["installed"])
        self.assertEqual(len(pin.status()["problems"]), 3)
        self.assertIn("bad-config", log)
        self.assertEqual(len(log.splitlines()), 1)

    def test_repo_wiring(self):
        body_path = ROOT / "ops/letta_patches/check_openrouter_pin_body.py"
        spec = importlib.util.spec_from_file_location("pin_check_fixture", body_path)
        body_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(body_module)
        compose = (ROOT / "docker-compose.letta.yml").read_text()
        pins, refused, problems = self.pin.parse_pins(body_module.compose_pins(compose))
        self.assertEqual(pins[MODEL], "mistral")
        self.assertFalse(refused or problems)
        for ext in ("py", "pth"):
            name = "hearth_openrouter_pin." + ext
            self.assertIn("- ./ops/letta_patches/" + name
                          + ":/app/.venv/lib/python3.11/site-packages/" + name + ":ro", compose)
        self.assertEqual(SOURCE.with_suffix(".pth").read_text(), "import hearth_openrouter_pin\n")
        self.assertEqual((ROOT / "scripts/run_offline_tests.py").read_text().count(
            '"probes/probe_openrouter_pin_units.py"'), 1)
        compile(body_path.read_text(), str(body_path), "exec")
        # This also catches future-import placement mistakes in the piped mode.
        compile(SOURCE.read_text() + "\n" + body_path.read_text(), "predeploy", "exec")
        self.assertEqual(body_module.compose_pins("services: {}"), "")
        for malformed in ('  HEARTH_OPENROUTER_PINS: "${PINS}"\n',
                          '  HEARTH_OPENROUTER_PINS: x=y\n  HEARTH_OPENROUTER_PINS: z=w\n'):
            with self.assertRaises(ValueError):
                body_module.compose_pins(malformed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
