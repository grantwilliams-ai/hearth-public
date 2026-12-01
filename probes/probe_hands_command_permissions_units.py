#!/usr/bin/env python3
"""H3: shell approval is explicit and confined to the existing Hands cage.

Pin the actual launch's argv assignment without importing the server, launching
processes, opening settings, using sockets or taking any being's turn.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parents[1]


def main() -> int:
    tree = ast.parse((REPO / "server.py").read_text(encoding="utf-8"))
    launch = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                  and n.name == "_launch_hands")
    assignments = [n.value for n in ast.walk(launch) if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "argv"
                           for t in n.targets)]
    assert len(assignments) == 1, "Hands must have one fixed launch argv"
    # Only evaluate the fixed argv expression, with synthetic values. No imports
    # or server startup; unexpected expression shapes fail before evaluation.
    allowed = (ast.List, ast.Constant, ast.Name, ast.Load, ast.Attribute,
               ast.Call, ast.BinOp, ast.Div)
    assert all(isinstance(n, allowed) for n in ast.walk(assignments[0]))
    scope = {"sys": SimpleNamespace(executable="synthetic-python"),
             "REPO_ROOT": Path("/synthetic/repo"), "being": "command-check-01",
             "HANDS_TIMEOUT_DEFAULT": 300,
             "HANDS_LETTA_CODE_BIN": Path("/synthetic/letta"), "str": str}
    argv = eval(compile(ast.Expression(assignments[0]), "<Hands argv>", "eval"),
                {"__builtins__": {}}, scope)
    boundary = argv.index("--")
    expected_tail = ["/synthetic/letta", "--backend", "api", "--new",
                     "--memfs-startup", "skip", "--permission-mode", "acceptEdits",
                     "--allowedTools", "Bash", "--output-format", "json"]
    results = [
        ("H3 shell commands are explicitly allowed; other approvals stay unchanged",
         argv[boundary + 1:] == expected_tail),
        ("H3 permissions apply only after the cage boundary, with the five-minute limit",
         argv[:boundary] == ["synthetic-python", "/synthetic/repo/scripts/hands_cage.py",
                             "--being", "command-check-01", "--timeout", "300"]),
    ]
    harness = ast.parse((REPO / "probes" / "probe_hands_startup_harness.py").read_text(
        encoding="utf-8"))
    harness_argv = next(ast.literal_eval(n.value) for n in harness.body
                        if isinstance(n, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "LETTA_CODE_ARGV"
                                for t in n.targets))
    results.append(("H3 startup harness pins the same explicit shell permission",
                    harness_argv == expected_tail[1:]))
    for name, ok in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    passed = sum(ok for _, ok in results)
    print(f"H3 COMMAND PERMISSIONS: PASS {passed} / FAIL {len(results) - passed}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
