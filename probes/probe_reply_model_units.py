#!/usr/bin/env python3
"""Which model wrote each reply: history rows and the chat export name it from
Letta's step record. Synthetic; no API or database."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import conversation_history  # noqa: E402
import export_chat_history  # noqa: E402
import server  # noqa: E402 — lazy Letta client; never called here (no serve())

failures: list[str] = []


def check(name: str, condition: bool) -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}")
    if not condition:
        failures.append(name)


T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def user(i: int) -> NS:
    return NS(id=f"msg-{i}", message_type="user_message", content=f"hello {i}",
              date=T0 + timedelta(seconds=i))


def reply(i: int, step: str | None) -> NS:
    return NS(id=f"msg-{i}", message_type="assistant_message", content=f"reply {i}",
              date=T0 + timedelta(seconds=i), step_id=step)


class FakeSteps:
    def __init__(self, handles: dict, broken: set | None = None,
                 slow: dict | None = None):
        self.handles = handles
        self.broken = set(broken or ())
        self.slow = dict(slow or {})
        self.reads: list[str] = []

    def retrieve(self, sid, timeout=None):
        self.reads.append(sid)
        if sid in self.slow:
            time.sleep(self.slow[sid])
        if sid in self.broken:
            raise RuntimeError("unreadable step")
        return NS(api_model_handle=self.handles.get(sid))


def fake_client(steps: FakeSteps) -> NS:
    return NS(steps=steps)


def test_helpers() -> None:
    print("[1] step lookup helper")
    conversation_history._STEP_MODELS.clear()
    check("a reply names its step",
          conversation_history.reply_step_id(reply(1, "step-a")) == "step-a")
    check("a user row names none", conversation_history.reply_step_id(
        NS(message_type="user_message", step_id="step-x")) is None)
    check("a moved-in reply with no step names none",
          conversation_history.reply_step_id(reply(1, None)) is None)

    steps = FakeSteps({"step-a": "openai/gpt-4o", "step-b": "anthropic/claude-haiku-4-5",
                       "step-c": None}, broken={"step-d"})
    got = conversation_history.step_models(
        fake_client(steps), ["step-a", "step-b", "step-c", "step-d", None, "step-a"])
    check("each step read once", sorted(steps.reads) == ["step-a", "step-b", "step-c", "step-d"])
    check("handles returned", got.get("step-a") == "openai/gpt-4o"
          and got.get("step-b") == "anthropic/claude-haiku-4-5")
    check("a step with no handle maps to None", "step-c" in got and got["step-c"] is None)
    check("an unreadable step is left out", "step-d" not in got)

    steps.reads.clear()
    steps.broken.clear()
    steps.handles["step-d"] = "openai/gpt-5.5"
    again = conversation_history.step_models(fake_client(steps), ["step-a", "step-d"])
    check("a read handle is kept (not read again)", "step-a" not in steps.reads)
    check("a failed read is tried again", steps.reads == ["step-d"]
          and again.get("step-d") == "openai/gpt-5.5")


def test_cache_and_budget() -> None:
    print("[1b] cache cap, failed reads, time budget")
    conversation_history._STEP_MODELS.clear()
    with mock.patch.object(conversation_history, "_STEP_MODELS_MAX", 3):
        steps = FakeSteps({f"s{i}": f"m/{i}" for i in range(5)})
        for i in range(5):  # one at a time, so the order is known
            conversation_history.step_models(fake_client(steps), [f"s{i}"])
        cache = conversation_history._STEP_MODELS
        check("cache held at its cap", len(cache) == 3)
        check("oldest dropped first", list(cache) == ["s2", "s3", "s4"])
        broken = FakeSteps({}, broken={"bad"})
        conversation_history.step_models(fake_client(broken), ["bad"])
        check("a failed read neither enters nor evicts",
              list(cache) == ["s2", "s3", "s4"])

    conversation_history._STEP_MODELS.clear()
    steps = FakeSteps({"fast": "m/fast", "slow": "m/slow"}, slow={"slow": 1.5})
    t = time.monotonic()
    got = conversation_history.step_models(fake_client(steps), ["fast", "slow"],
                                           budget_s=0.3)
    took = time.monotonic() - t
    check("budget honoured (returns well before the slow read)", took < 1.0)
    check("finished read named, unfinished left out",
          got.get("fast") == "m/fast" and "slow" not in got)
    time.sleep(1.6)
    steps.reads.clear()
    again = conversation_history.step_models(fake_client(steps), ["slow"])
    check("the late read is kept for next time",
          again.get("slow") == "m/slow" and steps.reads == [])


class CountingSteps(FakeSteps):
    """Records the most reads ever in flight at once."""

    def __init__(self, delay: float):
        super().__init__({})
        self.delay = delay
        self.now = 0
        self.peak = 0
        self.lock = threading.Lock()

    def retrieve(self, sid, timeout=None):
        with self.lock:
            self.reads.append(sid)
            self.now += 1
            self.peak = max(self.peak, self.now)
        time.sleep(self.delay)
        with self.lock:
            self.now -= 1
        return NS(api_model_handle=f"m/{sid}")


def test_admission_and_exit() -> None:
    print("[1c] shared cap, bounded admission, exit not held")
    conversation_history._STEP_MODELS.clear()
    steps = CountingSteps(delay=0.2)
    with mock.patch.object(conversation_history, "_STEP_SLOTS", threading.BoundedSemaphore(2)):
        t = time.monotonic()
        got = conversation_history.step_models(
            fake_client(steps), [f"c{i}" for i in range(50)], budget_s=0.5)
        took = time.monotonic() - t
        time.sleep(0.5)  # let admitted stragglers finish
    check("never more than the cap in flight", steps.peak <= 2)
    check("returns by the budget", took < 0.9)
    check("admits only what the budget allows (not all 50)",
          0 < len(steps.reads) < 50 and len(got) <= len(steps.reads))

    script = (
        "import sys, time; sys.path.insert(0, %r)\n"
        "import conversation_history as ch\n"
        "from types import SimpleNamespace as NS\n"
        "class S:\n"
        "    def retrieve(self, sid, timeout=None):\n"
        "        time.sleep(30); return NS(api_model_handle='x')\n"
        "print(ch.step_models(NS(steps=S()), ['a'], budget_s=0.2))\n"
    ) % str(REPO / "scripts")
    t = time.monotonic()
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True,
                          text=True, timeout=20)
    took = time.monotonic() - t
    check("a process exits while a read still runs", proc.returncode == 0 and took < 10)
    check("and reports nothing for it", proc.stdout.strip() == "{}")


def test_history_route() -> None:
    print("[2] /api/history rows carry the model")
    conversation_history._STEP_MODELS.clear()
    rows = [user(0), reply(1, "step-a"), user(2), reply(3, "step-b"), user(4), reply(5, None)]
    steps = FakeSteps({"step-a": "openai/gpt-4o", "step-b": "anthropic/claude-haiku-4-5"})
    with mock.patch.object(server, "client", fake_client(steps)), \
         mock.patch.object(server, "_resolve_agent_id", lambda b: "internal-a"), \
         mock.patch.object(server, "_resolve_primary",
                           lambda b: {"mode": "implicit", "conversation_id": None,
                                      "conversation_key": "k"}), \
         mock.patch.object(server, "_history_rows", lambda *a, **k: list(rows)), \
         mock.patch.object(server, "_shared_images_load", lambda b: []):
        page = asyncio.run(server.history(being="fixture", limit=200))
    replies = [r for r in page if r["role"] == "assistant"]
    check("three replies", len(replies) == 3)
    check("each reply names its own model",
          [r["model"] for r in replies]
          == ["openai/gpt-4o", "anthropic/claude-haiku-4-5", None])
    check("user rows carry no model", all("model" not in r for r in page if r["role"] == "user"))
    flat = repr(page)
    check("no step id or raw message id on the wire",
          "step-" not in flat and "msg-" not in flat)

    print("[3] only the page's replies are looked up")
    conversation_history._STEP_MODELS.clear()
    steps.reads.clear()
    with mock.patch.object(server, "client", fake_client(steps)), \
         mock.patch.object(server, "_resolve_agent_id", lambda b: "internal-a"), \
         mock.patch.object(server, "_resolve_primary",
                           lambda b: {"mode": "implicit", "conversation_id": None,
                                      "conversation_key": "k"}), \
         mock.patch.object(server, "_history_rows", lambda *a, **k: list(rows)), \
         mock.patch.object(server, "_shared_images_load", lambda b: []):
        page = asyncio.run(server.history(being="fixture", limit=3))
    check("a three-row page reads only its own step", steps.reads == ["step-b"])


def test_thread_shape() -> None:
    print("[4] profile-thread rows carry the model")
    conversation_history._STEP_MODELS.clear()
    rows = [user(0), reply(1, "step-a")]
    steps = FakeSteps({"step-a": "openai-proxy/hemmingway-1"})
    history = server._shape_thread_messages(rows, None, 200)
    with mock.patch.object(server, "client", fake_client(steps)):
        server._attach_reply_models(history, server._reply_steps(rows))
    check("thread reply named", history[-1].get("model") == "openai-proxy/hemmingway-1")
    check("no step id in thread rows", "step-" not in repr(history))


def test_export() -> None:
    print("[5] the chat export names each reply's model")
    conversation_history._STEP_MODELS.clear()
    rows = [user(0), reply(1, "step-a"), user(2), reply(3, None)]
    steps = FakeSteps({"step-a": "anthropic/claude-haiku-4-5"})
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "fixture" / "Memory").mkdir(parents=True)
        argv = ["export_chat_history.py", "--being", "fixture", "--all"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(export_chat_history, "BEINGS_ROOT", root), \
             mock.patch.object(export_chat_history, "load_env",
                               lambda: {"LETTA_SERVER_PASSWORD": "fixture"}), \
             mock.patch.object(export_chat_history, "resolve_agent_id", lambda a, b: "internal-a"), \
             mock.patch.object(export_chat_history, "Letta", lambda **k: fake_client(steps)), \
             mock.patch.object(export_chat_history.being_config, "primary_conversation",
                               lambda b: {"mode": "implicit"}), \
             mock.patch.object(export_chat_history.being_config, "primary_conversation_id",
                               lambda b: None), \
             mock.patch.object(export_chat_history.conversation_history,
                               "list_visible_messages", lambda *a, **k: list(rows)):
            code = export_chat_history.main()
        text = (root / "fixture" / "Memory" / "fixture_Archive_FULL.md").read_text()
    check("export ran", code == 0)
    check("named reply heading", "— Assistant · anthropic/claude-haiku-4-5" in text)
    check("unnamed reply keeps the plain heading",
          text.count("— Assistant\n") == 1)
    check("no step id in the archive", "step-" not in text)


def main() -> int:
    test_helpers()
    test_cache_and_budget()
    test_admission_and_exit()
    test_history_route()
    test_thread_shape()
    test_export()
    print()
    if failures:
        print(f"FAIL ({len(failures)}): {failures}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
