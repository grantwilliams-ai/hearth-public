#!/usr/bin/env python3
"""Probe — the legibility floor, read from the pages' own CSS (AGENTS.md §2.14).

The floor: text, notes and captions at 16px or larger; monospace at 15px or
larger; small labels at 14px or larger; nothing faint that is meant to be read.
A size under the floor is a defect, not a taste.

Before this probe the floor was held by eye, and a section head in the Hall sat
at 14.4px monospace (Kimi's audit, D8, 2026-10-11). This reads every
`font-size` a page declares — style blocks, inline styles and sizes set from
script — resolves it to pixels, and fails when one is under the floor.

How a size is judged:
  - a rule in a monospace family (its own, or one it inherits from a rule for
    the same element) needs 15px;
  - any other rule needs 16px, unless its selector is listed below as a SMALL
    LABEL (a badge, a tag, an uppercase field label, a button, a nav link) —
    those need 14px. A new sub-16px rule has to be added to that list on
    purpose, which is the point;
  - a size the probe cannot resolve to pixels (a percentage, a keyword, a
    viewport unit outside clamp()) fails: write it in px or rem.

Pages:
  STRICT  the Steward pages this probe's stream owns. (The public website
          left this repo on 2026-10-27 for work/sites/hearth.grantwilliams.ai;
          it is no longer judged here.)
  HARD    the Lounge and the Threshold console: only "nothing under 14px" is
          pinned here; their monospace labels at 14px are reported to their
          owners and can move to STRICT once raised.

Not judged: text drawn inside the website's floor-plan picture (`.bp-label`,
`.bp-sub`) — its size is in the drawing's own units and scales with the
picture.

Hermetic and bounded: reads a handful of files from the repo, no browser, no network.

Run:
    .venv/bin/python3 probes/probe_ui_legibility_floor_units.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent

TEXT_FLOOR = 16.0
MONO_FLOOR = 15.0
LABEL_FLOOR = 14.0

# Small labels, by page: the only non-monospace rules allowed under 16px.
STRICT_PAGES: dict[str, set[str]] = {
    "hearth-console.html": set(),
    "being-manager.html": {".list-row .badge", "#detail .badge"},
    "hearth-sessions.html": set(),
    "hearth-mailbox.html": {".pane-head", ".badge", ".tag", ".fld-label", ".btn.quiet"},
    "orchestra-console.html": {".ctx-label", ".metric .lab", ".rcol .rlab"},
    # The Lounge and the Threshold console were raised to the floor on
    # 2026-10-11 (final readiness pass): held to the strict rule, no label
    # allowance on the Lounge.
    "index.html": set(),
    # Both rules below inherit the monospace face (.btn, label.field) and sit at
    # the 15px monospace floor; the reader cannot see inheritance.
    "transporter/transporter-console.html": {
        ".btn.quiet", 'label.field[for="card-summarizer"]'},
}
HARD_PAGES: tuple = ()

# Drawn text whose size is in a picture's own units.
_DRAWN = {".bp-label", ".bp-sub"}

# Faint ink is allowed only on these decorative marks (not text to be read).
_FAINT_OK = {("hearth-sessions.html", "footer .ornament")}
_CONTRAST_PAGES = ("hearth-console.html", "being-manager.html", "hearth-sessions.html",
                   "hearth-mailbox.html", "orchestra-console.html", "index.html",
                   "transporter/transporter-console.html")
MIN_CONTRAST = 4.5

_MONO_RE = re.compile(r"font-family:[^;}]*(mono|Consolas|Courier)", re.I)
_FAMILY_RE = re.compile(r"font-family:", re.I)
_SIZE_RE = re.compile(r"font-size:\s*([^;}\"']+)")

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail and not ok else ""))


def _to_px(value: str, root: float, parent: float) -> float | None:
    """A declared size in pixels, or None when it cannot be resolved."""
    v = value.strip().lower().replace("!important", "").strip()
    m = re.fullmatch(r"clamp\(\s*([^,]+),.*\)", v)
    if m:                                   # clamp(min, …): the smallest it can be
        v = m.group(1).strip()
    m = re.fullmatch(r"(\d*\.?\d+)(px|rem|em)", v)
    if not m:
        return None
    n, unit = float(m.group(1)), m.group(2)
    return n if unit == "px" else n * (root if unit == "rem" else parent)


def _linked_styles(html: str) -> str:
    """Repo-local stylesheets a page links, so a size or colour there is read."""
    parts = []
    for href in re.findall(r"""href=["'](/[^"']+\.css)["']""", html):
        path = REPO / href.lstrip("/")
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def _rules(html: str) -> list[tuple[str, str]]:
    """(selector, body) for every rule in the page's style blocks and its
    linked local stylesheets; a rule inside @media is returned like any other."""
    out: list[tuple[str, str]] = []
    html = html + "\n<style>" + _linked_styles(html) + "</style>"
    for css in re.findall(r"<style[^>]*>(.*?)</style>", html, re.S):
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            for one in sel.split(","):
                one = " ".join(one.split())
                if one and not one.startswith("@"):
                    out.append((one, body))
    return out


def _within(short: str, long: str) -> bool:
    """True when every part of selector `short` appears, in order, in `long`
    (`.kv dt` within `#detail .kv dt`; `.inv` within `.inv .k`)."""
    it = iter(long.split())
    return all(part in it for part in short.split())


def _size_of(sel: str, rules: list[tuple[str, str]], root: float) -> float | None:
    for s, body in rules:
        if s == sel:
            m = _SIZE_RE.search(body)
            if m:
                return _to_px(m.group(1), root, root)
    return None


def page_findings(html: str, labels: set[str], *, strict: bool) -> list[str]:
    """Every size in the page that is under its floor, as plain lines."""
    rules = _rules(html)
    root = 16.0
    for sel, body in rules:
        if sel in ("html", ":root"):
            m = _SIZE_RE.search(body)
            px = _to_px(m.group(1), 16.0, 16.0) if m else None
            if px:
                root = px
    mono_sels = [s for s, b in rules if _MONO_RE.search(b)]
    bad: list[str] = []
    for sel, body in rules:
        m = _SIZE_RE.search(body)
        if not m or sel in _DRAWN:
            continue
        parent = root
        if " " in sel:                       # em is relative to the element it sits in
            parent = _size_of(sel.rsplit(" ", 1)[0], rules, root) or root
        px = _to_px(m.group(1), root, parent)
        if px is None:
            bad.append(f"{sel}: size '{m.group(1).strip()}' cannot be read as pixels")
            continue
        if not strict:
            floor = LABEL_FLOOR
        elif _MONO_RE.search(body) or (not _FAMILY_RE.search(body)
                                       and any(_within(ms, sel) for ms in mono_sels)):
            floor = MONO_FLOOR
        elif sel in labels:
            floor = LABEL_FLOOR
        else:
            floor = TEXT_FLOOR
        if px + 1e-6 < floor:
            bad.append(f"{sel}: {px:g}px is under the {floor:g}px floor")
    # Sizes outside the style blocks: inline styles and sizes set from script.
    body_html = re.sub(r"<style[^>]*>.*?</style>", "", html, flags=re.S)
    for line in body_html.splitlines():
        found = [m.group(1) for m in _SIZE_RE.finditer(line)]
        found += re.findall(r"fontSize\s*=\s*['\"]([^'\"]+)['\"]", line)
        for raw in found:
            px = _to_px(raw, root, root)
            if px is None:
                bad.append(f"inline size '{raw.strip()}' cannot be read as pixels")
                continue
            floor = (LABEL_FLOOR if not strict
                     else MONO_FLOOR if re.search(r"mono", line, re.I) else TEXT_FLOOR)
            if px + 1e-6 < floor:
                bad.append(f"inline: {px:g}px is under the {floor:g}px floor "
                           f"({line.strip()[:60]})")
    return bad


def _lum(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    chans = []
    for i in (0, 2, 4):
        c = int(h[i:i + 2], 16) / 255
        chans.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2]


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def faint_findings(page: str, html: str) -> list[str]:
    """Text colours too close to the page's background to read."""
    tokens = dict(re.findall(r"(--[\w-]+)\s*:\s*(#[0-9a-fA-F]{3,6})\b", html))
    bg = tokens.get("--bg-deep") or tokens.get("--bg")
    if not bg:
        return [f"{page}: no page background token found"]
    bad = []
    for sel, body in _rules(html):
        m = re.search(r"(?<![\w-])color:\s*(var\((--[\w-]+)\)|#[0-9a-fA-F]{3,6})", body)
        if not m or (page, sel) in _FAINT_OK:
            continue
        if re.search(r"background(-color)?:\s*(?!none|transparent)", body):
            continue                         # text on its own filled background
        colour = tokens.get(m.group(2)) if m.group(2) else m.group(1)
        if not colour or not re.fullmatch(r"#[0-9a-fA-F]{3,6}", colour):
            bad.append(f"{sel}: colour is not a hex colour")
            continue
        ratio = contrast(colour, bg)
        if ratio < MIN_CONTRAST:
            bad.append(f"{sel}: {colour} on {bg} is {ratio:.1f}:1")
    return bad


def section_self_check() -> None:
    """The reader itself: it must catch what it exists to catch."""
    print("\nR — the reader catches an under-floor size")
    page = ("<style>:root{--bg-deep:#0d1117;--ink-faint:#5e5a52}"
            ".a{font-family:var(--mono);font-size:0.9rem}"      # 14.4px mono — D8's shape
            ".b{font-size:15px}"                                  # text under 16
            ".lab{font-size:14px}"                                # an allowed label
            ".c{font-family:var(--mono);font-size:15px}"          # mono at the floor
            ".c .d{font-size:14px}"                               # inherits mono
            ".e{font-size:1rem}.e code{font-family:monospace;font-size:.85em}"
            ".f{font-size:90%}"
            ".g{font-size:clamp(.8rem,5vw,2rem)}"
            "@media(max-width:600px){.h{font-size:13px}}"
            ".faint{color:var(--ink-faint)}"
            "</style><p style=\"font-size:12px\">x</p>"
            "<script>el.style.fontSize = '13px';</script>")
    got = page_findings(page, {".lab"}, strict=True)
    text = "\n".join(got)
    check("R01 monospace at 0.9rem (14.4px) is caught", ".a: 14.4px" in text, text)
    check("R02 text at 15px is caught", ".b: 15px" in text, text)
    check("R03 a listed label at 14px passes; monospace at 15px passes",
          ".lab" not in text and "\n.c:" not in "\n" + text, text)
    check("R04 a 14px rule inside a monospace parent is held to 15px",
          ".c .d: 14px is under the 15px" in text, text)
    check("R05 an em size is resolved against its parent (.85em of 16px)",
          ".e code: 13.6px" in text, text)
    check("R06 a size that cannot be read as pixels fails", ".f: size '90%'" in text, text)
    check("R07 clamp() is judged by its smallest value", ".g: 12.8px" in text, text)
    check("R08 a rule inside @media is read", ".h: 13px" in text, text)
    check("R09 an inline style and a script-set size are read",
          "inline: 12px" in text and "inline: 13px" in text, text)
    hard = page_findings(page, set(), strict=False)
    check("R10 the hard floor alone still catches what is under 14px",
          any(".h: 13px" in x for x in hard) and not any(x.startswith(".b:") for x in hard),
          "\n".join(hard))
    faint = faint_findings("t.html", page)
    check("R11 faint ink on the page background is caught",
          any(x.startswith(".faint") for x in faint), "\n".join(faint))
    rgba = faint_findings("t.html",
                          "<style>:root{--bg:#fff;--ink:rgba(0,0,0,.4)}"
                          ".dim{color:var(--ink)}</style>")
    check("R12 a non-hex colour token is a failure, not a skip",
          any("not a hex colour" in x for x in rgba), "\n".join(rgba))
    fonts = (REPO / "fonts" / "fonts.css").read_text(encoding="utf-8")
    check("R13 a linked stylesheet is read: fonts.css declares no size and no colour",
          "font-size" not in fonts and "color:" not in fonts)


def section_pages() -> None:
    print("\nP — every size the pages declare")
    for page, labels in STRICT_PAGES.items():
        html = (REPO / page).read_text(encoding="utf-8")
        check(f"P  {page}: the page declares sizes at all", "font-size" in html)
        bad = page_findings(html, labels, strict=True)
        check(f"P  {page}: text 16px, monospace 15px, small labels 14px",
              not bad, "; ".join(bad[:12]))
        rules = {s for s, _ in _rules(html)}
        stale = sorted(labels - rules)
        check(f"P  {page}: every listed small label still exists on the page",
              not stale, f"remove from the list: {stale}")
    for page in HARD_PAGES:
        html = (REPO / page).read_text(encoding="utf-8")
        bad = page_findings(html, set(), strict=False)
        check(f"P  {page}: nothing under 14px", not bad, "; ".join(bad[:12]))


def section_d8() -> None:
    print("\nD — the named defect")
    html = (REPO / "hearth-console.html").read_text(encoding="utf-8")
    body = next((b for s, b in _rules(html) if s == ".section-head h2"), "")
    m = _SIZE_RE.search(body)
    px = _to_px(m.group(1), 16.0, 16.0) if m else None
    check("D8 the Hall's section heads are monospace at 15px or larger",
          bool(_MONO_RE.search(body)) and px is not None and px >= MONO_FLOOR,
          f"size {px}")


def section_faint() -> None:
    print("\nF — nothing faint that is meant to be read")
    for page in _CONTRAST_PAGES:
        html = (REPO / page).read_text(encoding="utf-8")
        bad = faint_findings(page, html)
        check(f"F  {page}: every text colour is at least {MIN_CONTRAST}:1 on the page",
              not bad, "; ".join(bad[:12]))
    bm = (REPO / "being-manager.html").read_text(encoding="utf-8")
    dim = re.findall(r"cssText\s*=\s*'[^']*opacity:\s*0?\.([0-6])\d*", bm)
    check("F  being-manager: no row that carries a reason is dimmed below 0.7", not dim, str(dim))


def main() -> int:
    print("probe_ui_legibility_floor_units — the legibility floor (AGENTS.md §2.14)")
    section_self_check()
    section_pages()
    section_d8()
    section_faint()
    failed = [c for c, ok, _ in _results if not ok]
    print(f"\nSummary: {len(_results) - len(failed)}/{len(_results)} PASS"
          + (f" — FAILURES: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
