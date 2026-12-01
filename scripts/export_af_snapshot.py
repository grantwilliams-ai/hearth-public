#!/usr/bin/env python3
"""Export a Letta AgentFile (.af) snapshot for a named being.

Resolves agent_id from /mnt/vault/beings/<being>.yaml, calls
client.agents.export_file, and writes the result to
/mnt/vault/probes/<being>/<being>_<label>_<YYYYMMDD_HHMMSS>.af.

Usage:
    .venv/bin/python scripts/export_af_snapshot.py --being <name>
    .venv/bin/python scripts/export_af_snapshot.py --being <name> --label pre-matrix

Safety:
    - Refuses to export if the being's YAML has status: archived
    - Never prints agent_id or .af contents
    - No model calls; no messages sent
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import yaml
from letta_client import Letta

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
BEINGS_ROOT = Path("/mnt/vault/beings")
PROBES_ROOT = Path("/mnt/vault/probes")

# PRES-001: safe token grammar for --being / --label. First char alphanumeric
# (so no leading dot/dash), then letters/digits/dot/underscore/hyphen only.
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(2)


def safe_name(value: str, kind: str) -> str:
    """Validate a being/label token and return it; die() on any violation.

    Grammar ^[A-Za-z0-9][A-Za-z0-9._-]*$, max 64 chars. Rejects empty, a path
    separator (/ or \\), '..', a null byte, a leading dot/dash, and anything
    outside the grammar. Pure + importable (no side effects beyond die())."""
    if not value:
        die(f"{kind} is empty")
    if len(value) > 64:
        die(f"{kind} exceeds 64 characters")
    if "\x00" in value:
        die(f"{kind} contains a null byte")
    if "/" in value or "\\" in value:
        die(f"{kind} contains a path separator")
    if ".." in value:
        die(f"{kind} contains '..'")
    if not _SAFE_NAME_RE.fullmatch(value):
        die(f"{kind} is not a safe token (allowed: letters, digits, '.', '_', "
            f"'-'; no leading '.' or '-')")
    return value


def assert_within(path: Path, root: Path, kind: str) -> Path:
    """Resolve `path` and require it to stay within resolved `root`; die() on an
    escape (a '..' segment, an absolute escape, or a symlinked dir pointing
    outside the root). Returns the resolved path. Importable for tests."""
    try:
        root_resolved = root.resolve()
        resolved = path.resolve()
    except OSError:
        die(f"{kind} path could not be resolved")
    if resolved != root_resolved and root_resolved not in resolved.parents:
        die(f"{kind} path escapes its root")
    return resolved


def atomic_write_bytes(out_path: Path, data: bytes) -> None:
    """Atomically write `data` to out_path: a 0600 temp file in the SAME target
    dir, fsync, then os.replace — so the final file appears only after a
    successful replace. On ANY exception the temp is unlinked and the error
    re-raised (no partial final file, no .tmp residue). Importable for tests."""
    out_dir = out_path.parent
    fd, tmp_name = tempfile.mkstemp(dir=str(out_dir), suffix=".af.tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(out_path))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def load_env() -> dict[str, str]:
    if not ENV_FILE.is_file():
        die(f"missing {ENV_FILE}")
    env: dict[str, str] = {}
    for raw in ENV_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def read_being_yaml(being: str) -> dict[str, str]:
    """Top-level scalar fields of the being manifest, via yaml.safe_load.

    BUG-50: the old flat line parser took the LAST occurrence of a key at
    ANY depth, so a nested `status:` / `agent_id:` line (e.g. under
    `runtime:`) could shadow the top-level value — a wrong archived verdict,
    worst case the wrong agent exported. Only top-level scalars are
    returned; nested mappings never shadow.
    """
    yaml_path = BEINGS_ROOT / f"{being}.yaml"
    assert_within(yaml_path, BEINGS_ROOT, "being YAML")   # PRES-001 containment
    if not yaml_path.is_file():
        die(f"being YAML not found: {yaml_path}")
    try:
        doc = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError:
        die(f"being YAML is not valid YAML: {yaml_path}")
    if not isinstance(doc, dict):
        die(f"being YAML is not a mapping: {yaml_path}")
    return {str(k): str(v) for k, v in doc.items()
            if isinstance(v, (str, int, float, bool))}


def main() -> None:
    parser = argparse.ArgumentParser(description="Export a Letta .af snapshot for a being")
    parser.add_argument("--being", required=True, help="being name (matches /mnt/vault/beings/<being>.yaml)")
    parser.add_argument("--label", default="snapshot", help="short label appended to filename (default: snapshot)")
    args = parser.parse_args()

    being = safe_name(args.being.strip(), "--being")
    label = safe_name(args.label.strip() or "snapshot", "--label")

    fields = read_being_yaml(being)
    if fields.get("status", "").lower() == "archived":
        die(f"being {being!r} is archived — refusing to export")
    agent_id = fields.get("agent_id")
    if not agent_id:
        die(f"no agent_id found in /mnt/vault/beings/{being}.yaml")

    env = load_env()
    if "LETTA_SERVER_PASSWORD" not in env:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")

    client = Letta(
        base_url=env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
        api_key=env["LETTA_SERVER_PASSWORD"],
    )

    af_content = client.agents.export_file(agent_id=agent_id)
    if isinstance(af_content, str):
        return_type = "str"
        af_bytes = af_content.encode("utf-8")
    elif isinstance(af_content, (bytes, bytearray)):
        return_type = "bytes"
        af_bytes = bytes(af_content)
    else:
        die(f"unexpected export_file return type: {type(af_content).__name__}")

    out_dir = PROBES_ROOT / being
    # PRES-001: containment BEFORE mkdir so an escaping `being` never creates a
    # directory; the post-mkdir check then catches a pre-existing symlinked dir
    # that escapes PROBES_ROOT. Both fail before any write.
    assert_within(out_dir, PROBES_ROOT, "output dir")
    out_dir.mkdir(parents=True, exist_ok=True)
    assert_within(out_dir, PROBES_ROOT, "output dir")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"{being}_{label}_{timestamp}.af"
    # PRES-001: the final file path must also stay in-root (a label can't carry
    # the path out) before we write.
    assert_within(out_path, PROBES_ROOT, "output file")
    atomic_write_bytes(out_path, af_bytes)

    print(f"output:      {out_path}")
    print(f"size_bytes:  {len(af_bytes)}")
    print(f"return_type: {return_type}")


if __name__ == "__main__":
    main()
