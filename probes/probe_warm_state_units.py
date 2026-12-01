#!/usr/bin/env python3
"""Units for `scripts/warm_state.py` — the lifecycle side of the warm proxy's
on-disk state (WARM_WAKE_PLAN Phase 3).

Why this exists: the warm proxy (`ops/warm_proxy.py`) leaves, per llama.cpp
alias, a being's last prompt (`<key>.json`) and its saved KV slot (`<key>.bin`)
under `<state-dir>/<alias>/`. Those files are the being's prompt and working
state. A being or probe teardown that forgets them leaves a resident's prompt on
disk after the resident is gone — the one residue class the residue report
cannot see. These units pin the sweep the teardowns call:

  - the key is sha256(agent id)[:16] and EQUALS the proxy's own derivation
    (one drift here and the sweep silently removes nothing);
  - the sweep removes exactly the swept agents' files across EVERY alias dir —
    .json, .bin and the proxy's dotted atomic-write leftovers — and nothing
    else: another being's files, unrelated files, and the directories stay
    (llama-server refuses to start without its --slot-save-path);
  - a missing state root is "nothing to sweep", never an error;
  - HEARTH_WARM_STATE_DIR relocates the root; an explicit root wins over it;
  - empty / falsy agent ids never expand to a glob over everything.

Runner: .venv/bin/python3 probes/probe_warm_state_units.py   (SAFE: temp dirs only)
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "ops"))

import warm_state  # noqa: E402
import warm_proxy  # noqa: E402

FAILS: list[str] = []
N = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global N
    N += 1
    print(f"  {'ok ' if cond else 'FAIL'} {label}{(' — ' + detail) if (detail and not cond) else ''}")
    if not cond:
        FAILS.append(label)


def touch(p: Path, data: bytes = b"x") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def main() -> int:
    a, b, c = "agent-11111111-aaaa-4aaa-8aaa-111111111111", "agent-22222222-bbbb-4bbb-8bbb-222222222222", "agent-33333333-cccc-4ccc-8ccc-333333333333"
    ka, kb, kc = (warm_state.being_key_for(x) for x in (a, b, c))

    print("[1] key derivation")
    check("key is 16 hex chars", len(ka) == 16 and all(ch in "0123456789abcdef" for ch in ka))
    check("key equals the proxy's derivation", ka == warm_proxy.being_key_for(a) and kb == warm_proxy.being_key_for(b))
    check("distinct agents, distinct keys", len({ka, kb, kc}) == 3)
    check("the raw id never appears in the key", a not in ka and a.split("-", 1)[1][:8] not in ka)

    print("[2] find + sweep across alias dirs")
    with tempfile.TemporaryDirectory(prefix="warm-state-units-") as td:
        root = Path(td) / "warm"
        g = root / "glm-4.7-flash"
        q = root / "qwen3-235b-2507"
        keep: list[Path] = []
        gone: list[Path] = []
        gone += [touch(g / f"{ka}.json"), touch(g / f"{ka}.bin"), touch(g / f".{ka}.json.tmp-123-456")]
        gone += [touch(q / f"{ka}.json"), touch(q / f"{ka}.bin"), touch(q / f"{kb}.json"), touch(q / f"{kb}.bin")]
        keep += [touch(g / f"{kc}.json"), touch(g / f"{kc}.bin"), touch(q / f"{kc}.json")]
        keep += [touch(g / "README"), touch(root / f"{ka}.json")]  # a stray at the root is not an alias file
        (root / "empty-alias").mkdir()
        found = warm_state.find([a, b], root)
        check("find lists every file of the swept agents", sorted(found) == sorted(gone), f"{len(found)} vs {len(gone)}")
        check("find lists none of the kept files", not (set(found) & set(keep)))
        res = warm_state.sweep([a, b], root)
        check("sweep removed exactly those files", res["removed"] == len(gone) and all(not p.exists() for p in gone), str(res))
        check("sweep reports both alias dirs touched, no errors", res["aliases"] == 2 and res["errors"] == 0 and res["present"], str(res))
        check("other being's files and unrelated files stay", all(p.exists() for p in keep))
        check("directories stay (llama-server needs its --slot-save-path)", g.is_dir() and q.is_dir() and (root / "empty-alias").is_dir())
        res2 = warm_state.sweep([a, b], root)
        check("a second sweep is a no-op", res2["removed"] == 0 and res2["errors"] == 0, str(res2))
        check("an unknown agent sweeps nothing", warm_state.sweep(["agent-99999999-dddd-4ddd-8ddd-999999999999"], root)["removed"] == 0)
        check("falsy ids never expand to a glob", warm_state.find(["", None], root) == [] and warm_state.sweep([""], root)["removed"] == 0)  # type: ignore[list-item]
        check("kept files still there after those", all(p.exists() for p in keep))

        print("[3] missing root, env override, explicit root")
        missing = Path(td) / "nowhere"
        res3 = warm_state.sweep([a], missing)
        check("missing root: nothing swept, present=False, no error",
              res3["removed"] == 0 and res3["errors"] == 0 and res3["aliases"] == 0
              and res3["present"] is False and res3["unreadable"] is False, str(res3))
        old = os.environ.get(warm_state.ENV_VAR)
        try:
            os.environ[warm_state.ENV_VAR] = str(root)
            check("env override selects the root", warm_state.state_dir() == root)
            touch(q / f"{kc}.bin")
            check("default-root sweep uses the env root", warm_state.sweep([c])["removed"] >= 1 and not (q / f"{kc}.bin").exists())
            other = Path(td) / "other"
            touch(other / "alias" / f"{kc}.json")
            check("an explicit root wins over the env", warm_state.sweep([c], other)["removed"] == 1)
        finally:
            if old is None:
                os.environ.pop(warm_state.ENV_VAR, None)
            else:
                os.environ[warm_state.ENV_VAR] = old
        # The hermetic guard gives this process a private warm folder, so "without the env"
        # is made explicit here. state_dir() only names the path — nothing is opened.
        with mock.patch.dict(os.environ):
            os.environ.pop(warm_state.ENV_VAR, None)
            check("without the env the default is the proxy's state dir",
                  warm_state.state_dir() == warm_proxy.DEFAULT_STATE_DIR == warm_state.DEFAULT_STATE_DIR)

    _exact_and_hostile()
    _replacement_between_open_and_delete()
    _removal_path()
    _fallback_ownership()

    print(f"\n{N - len(FAILS)}/{N} checks passed")
    if FAILS:
        print("FAILED: " + "; ".join(FAILS))
        return 1
    return 0


def _exact_and_hostile() -> None:
    import contextlib
    import io
    import being_lifecycle

    print("[4] exact names, links, and an unreadable alias")
    agent = "agent-exact-0000-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    key = warm_state.being_key_for(agent)
    with tempfile.TemporaryDirectory(prefix="warm-exact-") as td:
        root = Path(td) / "warm"
        alias = root / "glm"
        alias.mkdir(parents=True)
        real = [
            touch(alias / f"{key}.json"),
            touch(alias / f"{key}.bin"),
            touch(alias / f".{key}.json.tmp-9-8"),
        ]
        lookalike = touch(alias / f"{key}.notes")
        res = warm_state.sweep([agent], root)
        check("each real name is deleted and a look-alike extension is kept",
              res["removed"] == 3 and res["errors"] == 0
              and all(not p.exists() for p in real) and lookalike.exists()
              and res["not_ours"] == 1,
              str(res))

    with tempfile.TemporaryDirectory(prefix="warm-link-") as td:
        base = Path(td)
        outside = base / "outside"
        outside_alias = outside / "glm"
        outside_file = touch(outside_alias / f"{key}.json", b"keep-me")
        linked_root = base / "linked-warm"
        linked_root.symlink_to(outside, target_is_directory=True)
        res = warm_state.sweep([agent], linked_root)
        check("a symlinked state folder deletes nothing outside",
              outside_file.read_bytes() == b"keep-me" and res["removed"] == 0
              and res["errors"] >= 1 and res["unreadable"],
              str(res))

        real_root = base / "real-warm"
        (real_root).mkdir()
        alias_link = real_root / "glm"
        alias_link.symlink_to(outside_alias, target_is_directory=True)
        res = warm_state.sweep([agent], real_root)
        check("a symlinked alias folder deletes nothing outside",
              outside_file.read_bytes() == b"keep-me" and res["removed"] == 0
              and res["errors"] >= 1,
              str(res))

        plain = real_root / "plain"
        plain.mkdir()
        target = base / "file-target"
        target.write_bytes(b"keep-file")
        link = plain / f"{key}.json"
        link.symlink_to(target)
        res = warm_state.sweep([agent], real_root)
        check("a symlinked file deletes nothing outside",
              target.read_bytes() == b"keep-file" and link.is_symlink()
              and res["removed"] == 0 and res["errors"] >= 1,
              str(res))

    with tempfile.TemporaryDirectory(prefix="warm-mark-") as td:
        base = Path(td)
        outside = base / "outside"
        outside_file = touch(outside / "glm" / f"{key}.json", b"keep-link")
        linked = base / "linked"
        linked.symlink_to(outside, target_is_directory=True)
        old = os.environ.get(warm_state.ENV_VAR)
        out = io.StringIO()
        try:
            os.environ[warm_state.ENV_VAR] = str(linked)
            with contextlib.redirect_stdout(out):
                being_lifecycle._sweep_warm("disposable-warm", [agent])
        finally:
            if old is None:
                os.environ.pop(warm_state.ENV_VAR, None)
            else:
                os.environ[warm_state.ENV_VAR] = old
        lines = [ln.strip() for ln in out.getvalue().splitlines()]
        check("a refused state-folder link prints the fixed marker and "
              "deletes nothing outside",
              lines == [being_lifecycle.WARM_CLEANUP_INCOMPLETE]
              and outside_file.read_bytes() == b"keep-link"
              and str(linked) not in out.getvalue(),
              f"lines={lines!r}")

    if os.geteuid() == 0:
        check("unreadable alias skipped when running as root", True)
        return
    with tempfile.TemporaryDirectory(prefix="warm-unread-") as td:
        root = Path(td) / "warm"
        hidden = root / "glm"
        hidden.mkdir(parents=True)
        kept = touch(hidden / f"{key}.json", b"still")
        hidden.chmod(0)
        old = os.environ.get(warm_state.ENV_VAR)
        err = io.StringIO()
        try:
            os.environ[warm_state.ENV_VAR] = str(root)
            with contextlib.redirect_stderr(err):
                being_lifecycle._sweep_warm("probe-warm", [agent])
            res = warm_state.sweep([agent], root)
        finally:
            hidden.chmod(0o700)
            if old is None:
                os.environ.pop(warm_state.ENV_VAR, None)
            else:
                os.environ[warm_state.ENV_VAR] = old
        said = err.getvalue()
        check("an unreadable alias warns and counts an error, and the file stays",
              "saved prompts could not be checked; some may remain under "
              in said and str(root) in said
              and res["errors"] >= 1 and kept.read_bytes() == b"still",
              f"said={said!r} res={res}")


def _removal_path() -> None:
    """Remove being, agent already gone: the saved prompt is deleted by that path."""
    import contextlib
    import io
    from argparse import Namespace
    import yaml
    import being_lifecycle as bl
    import probe_lifecycle as pl
    import turn_lease

    print("[5] removal deletes the gone agent's saved prompt")
    name = "disposable-warm-01"
    agent = "agent-gone-1111-aaaa-4aaa-8aaa-111111111111"
    key = warm_state.being_key_for(agent)

    class _Agents:
        def list(self, name=None, limit=None):
            return []

        def delete(self, agent_id=None):
            raise AssertionError("no live agent to delete")

    class _Stub:
        def __init__(self, *a, **k):
            self.agents = _Agents()

    with tempfile.TemporaryDirectory(prefix="warm-remove-") as td:
        tmp = Path(td)
        beings = tmp / "beings"
        beings.mkdir()
        (beings / f"{name}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "agent_id": agent,
            "name": name}), encoding="utf-8")
        (beings / name).mkdir()
        orch = tmp / "orchestra"
        for sub in ("leases", "floor", "pauses"):
            (orch / sub).mkdir(parents=True)
        (orch / "leases" / f"{name}.lease").write_text("{}", encoding="utf-8")
        warm = tmp / "warm" / "glm"
        prompt = touch(warm / f"{key}.json", b"prompt")
        old = os.environ.get(warm_state.ENV_VAR)
        os.environ[warm_state.ENV_VAR] = str(tmp / "warm")
        patches = [
            mock.patch.object(bl, "BEINGS_ROOT", beings),
            mock.patch.object(pl, "BEINGS_ROOT", beings),
            mock.patch.object(bl, "LOG_FILE", beings / "_lifecycle.log"),
            mock.patch.object(bl, "Letta", _Stub),
            mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"),
            mock.patch.object(pl, "TURN_STORE_PATH", tmp / "turns.sqlite3"),
            mock.patch.object(pl, "ORCHESTRA_ROOT", orch),
            mock.patch.object(pl, "load_env", lambda: {
                "LETTA_BASE_URL": "http://127.0.0.1:9",
                "LETTA_SERVER_PASSWORD": "pw"}),
            mock.patch.object(pl, "_get_probe_tools", lambda c, ident: []),
            mock.patch.object(pl, "_deregister_tools", lambda *a, **k: None),
        ]
        try:
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                (tmp / "leases").mkdir(parents=True, exist_ok=True)
                ns = Namespace(name=name, confirmed=True, dry_run=False,
                               external_ack=False, lease_fd=None)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), \
                        contextlib.redirect_stderr(io.StringIO()):
                    rc = bl.cmd_delete(ns)
        finally:
            if old is None:
                os.environ.pop(warm_state.ENV_VAR, None)
            else:
                os.environ[warm_state.ENV_VAR] = old
        check("Remove being deletes the gone agent's saved prompt",
              rc == 0 and not prompt.exists(),
              f"rc={rc} exists={prompt.exists()} out={buf.getvalue()[:400]}")


def _replacement_between_open_and_delete() -> None:
    """A state folder replaced by a link between the open and the delete
    must not redirect the delete into the second tree."""
    print("[4b] a replaced state folder does not redirect the delete")
    agent = "agent-replace-0000-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    key = warm_state.being_key_for(agent)
    with tempfile.TemporaryDirectory(prefix="warm-replace-") as td:
        base = Path(td)
        state = base / "state"
        second = base / "second"
        touch(state / "glm" / f"{key}.json", b"real")
        decoy = touch(second / "glm" / f"{key}.json", b"decoy")
        moved = base / "state-moved"
        swapped = {"n": 0}
        real_unlink = warm_state._unlink_owned

        def _swap_then(fd, name):
            if swapped["n"] == 0:
                swapped["n"] += 1
                state.rename(moved)
                state.symlink_to(second, target_is_directory=True)
            return real_unlink(fd, name)

        with mock.patch.object(warm_state, "_unlink_owned", _swap_then):
            res = warm_state.sweep([agent], state)
        kept_decoy = decoy.read_bytes() == b"decoy"
        real_gone = not (moved / "glm" / f"{key}.json").exists()
        check("a state folder swapped for a link between open and delete "
              "removes nothing in the second tree",
              swapped["n"] == 1 and kept_decoy and real_gone
              and res["removed"] == 1,
              f"swapped={swapped['n']} decoy={decoy.read_bytes()!r} "
              f"real_gone={real_gone} res={res}")


def _fallback_ownership() -> None:
    """A gone-agent sweep must not delete a living home's saved prompt."""
    import contextlib
    import io
    from argparse import Namespace
    from types import SimpleNamespace
    import yaml
    import being_lifecycle as bl
    import probe_lifecycle as pl
    import turn_lease

    print("[6] a shared or unknown id is not swept")
    name = "disposable-warm-02"
    agent = "agent-shared-2222-bbbb-4bbb-8bbb-222222222222"

    def _run(extra_yaml=None, listed=None, unreadable_manifest=False,
             unlistable=False, bad_utf8=False):
        key = warm_state.being_key_for(agent)

        class _Agents:
            def list(self, name=None, limit=None):
                return list(listed or [])

            def delete(self, agent_id=None):
                raise AssertionError("no live delete")

        class _Stub:
            def __init__(self, *a, **k):
                self.agents = _Agents()

        td = tempfile.TemporaryDirectory(prefix="warm-own-")
        tmp = Path(td.name)
        beings = tmp / "beings"
        beings.mkdir()
        (beings / f"{name}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "agent_id": agent,
            "name": name}), encoding="utf-8")
        if extra_yaml:
            (beings / "other-home.yaml").write_text(
                yaml.safe_dump(extra_yaml), encoding="utf-8")
        if unreadable_manifest:
            (beings / "other.yaml").mkdir()
        if bad_utf8:
            (beings / "sibling.yaml").write_bytes(b"name: x\nagent_id: \xff\n")
        (beings / name).mkdir()
        orch = tmp / "orchestra"
        for sub in ("leases", "floor", "pauses"):
            (orch / sub).mkdir(parents=True)
        (orch / "leases" / f"{name}.lease").write_text("{}", encoding="utf-8")
        (tmp / "leases").mkdir()
        prompt = touch(tmp / "warm" / "glm" / f"{key}.json", b"keep")
        old = os.environ.get(warm_state.ENV_VAR)
        os.environ[warm_state.ENV_VAR] = str(tmp / "warm")
        buf = io.StringIO()
        if unlistable:
            beings.chmod(0o311)
        try:
            with contextlib.ExitStack() as stack:
                for p in (
                        mock.patch.object(bl, "BEINGS_ROOT", beings),
                        mock.patch.object(pl, "BEINGS_ROOT", beings),
                        mock.patch.object(bl, "LOG_FILE", beings / "_log"),
                        mock.patch.object(bl, "Letta", _Stub),
                        mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"),
                        mock.patch.object(pl, "TURN_STORE_PATH", tmp / "turns.sqlite3"),
                        mock.patch.object(pl, "ORCHESTRA_ROOT", orch),
                        mock.patch.object(pl, "load_env", lambda: {
                            "LETTA_BASE_URL": "http://127.0.0.1:9",
                            "LETTA_SERVER_PASSWORD": "pw"}),
                        mock.patch.object(pl, "_get_probe_tools", lambda c, ident: []),
                        mock.patch.object(pl, "_deregister_tools", lambda *a, **k: None)):
                    stack.enter_context(p)
                ns = Namespace(name=name, confirmed=True, dry_run=False,
                               external_ack=False, lease_fd=None)
                with contextlib.redirect_stdout(buf), \
                        contextlib.redirect_stderr(io.StringIO()):
                    rc = bl.cmd_delete(ns)
            remains = prompt.exists()
            said = buf.getvalue()
        finally:
            if unlistable:
                beings.chmod(0o755)
            if old is None:
                os.environ.pop(warm_state.ENV_VAR, None)
            else:
                os.environ[warm_state.ENV_VAR] = old
            td.cleanup()
        return rc, remains, said

    rc, remains, said = _run(extra_yaml={
        "schema_version": 1, "status": "active", "agent_id": agent,
        "name": "other-home"})
    check("another home naming the same id keeps the saved prompt",
          rc == 0 and remains and "another home names the same agent" in said
          and agent not in said,
          f"rc={rc} remains={remains} said={said!r}")
    rc, remains, said = _run(listed=[
        SimpleNamespace(id=agent, name="other-live")])
    check("a live agent with that id, under any name, keeps the saved prompt",
          rc == 0 and remains and "a live agent still has that id" in said
          and agent not in said,
          f"rc={rc} remains={remains} said={said!r}")
    rc, remains, said = _run(unreadable_manifest=True)
    check("when another home's manifest cannot be read, the saved prompt is kept",
          rc == 0 and remains and "could not tell" in said and agent not in said,
          f"rc={rc} remains={remains} said={said!r}")
    if os.geteuid() == 0:
        check("an unlistable homes folder keeps the saved prompt (skipped as root)",
              True)
    else:
        rc, remains, said = _run(unlistable=True)
        why = [ln.strip() for ln in said.splitlines()
               if "could not tell" in ln]
        check("an unlistable homes folder keeps the saved prompt, says so "
              "in one plain line, and the removal still finishes",
              rc == 0 and remains and why == [
                  "saved prompts left in place: could not tell whether they "
                  "belong only to this home"]
              and "Traceback" not in said and agent not in said,
              f"rc={rc} remains={remains} said={said!r}")
    rc, remains, said = _run(bad_utf8=True)
    why = [ln.strip() for ln in said.splitlines() if "could not tell" in ln]
    check("a sibling manifest that is not valid UTF-8 keeps the saved prompt, "
          "says so in one plain line, and the removal still finishes",
          rc == 0 and remains and why == [
              "saved prompts left in place: could not tell whether they "
              "belong only to this home"]
          and "Traceback" not in said and "UnicodeDecodeError" not in said
          and agent not in said,
          f"rc={rc} remains={remains} said={said!r}")
    import being_lifecycle as bl_mark
    marked = [ln.strip() for ln in said.splitlines()
              if ln.strip() == bl_mark.WARM_CLEANUP_INCOMPLETE]
    check("a skipped saved-prompt cleanup prints one fixed marker line",
          marked == [bl_mark.WARM_CLEANUP_INCOMPLETE],
          f"marked={marked!r}")


if __name__ == "__main__":
    sys.exit(main())
