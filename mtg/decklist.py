"""Turn a pasted/exported decklist (Moxfield, Archidekt, ManaBox, MTGO, plain
names) into a Forge .dck file."""
from __future__ import annotations

import re
from pathlib import Path

from .builder import BASIC_NAMES, forge_name, slug

LINE = re.compile(
    r"^\s*(?:(?P<qty>\d+)\s*x?\s+)?"          # 1x / 1 / (none)
    r"(?P<name>.+?)"                           # card name
    r"(?:\s+\((?P<set>[A-Za-z0-9]{2,6})\)\s*(?P<num>[\w\-★*]+)?)?"   # (set) number
    r"(?P<rest>\s+\*[A-Z]\*.*|\s+\[.*\].*|\s+\^.*)?\s*$")          # *F* foil, [tags], ^tags^
SECTION = re.compile(r"^\s*(//\s*)?(commander|deck|main|mainboard|sideboard|maybeboard|companion|"
                     r"considering|tokens)\s*:?\s*(\(\d+\))?\s*$", re.I)


def parse(text: str) -> tuple[list[tuple[str, int, bool]], list[str]]:
    """Returns ([(name, qty, is_commander)], skipped_lines)."""
    out, skipped = [], []
    section = "main"
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sec = SECTION.match(line)
        if sec:
            section = sec.group(2).lower()
            continue
        if section in ("sideboard", "maybeboard", "considering", "tokens"):
            continue
        m = LINE.match(line)
        if not m:
            skipped.append(line)
            continue
        name = m.group("name").strip()
        tags = (m.group("rest") or "").lower()
        is_cmd = section == "commander" or "commander" in tags
        out.append((name, int(m.group("qty") or 1), is_cmd))
    return out, skipped


def convert(db, text: str, deck_name: str, commander: str | None, out_dir: Path) -> tuple[Path, list[str]]:
    entries, skipped = parse(text)
    notes = [f"skipped line: {s}" for s in skipped[:10]]
    if commander:
        entries = [(n, q, n.lower().split(" // ")[0] == commander.lower().split(" // ")[0]) for n, q, _ in entries]
        if not any(c for *_, c in entries):
            entries.insert(0, (commander, 1, True))
    cmds = [(n, q) for n, q, c in entries if c]
    if not cmds:
        raise SystemExit("Couldn't tell which card is the commander. Add  --commander \"Card Name\"")

    def resolve(name: str) -> str:
        card = db.card_by_name(name) or db.card_by_name(name.split(" // ")[0].strip())
        if card is None:
            notes.append(f"unknown card (kept as typed): {name}")
            return name.split(" // ")[0].strip()
        return forge_name(card)

    commander_lines = [f"1 {resolve(n)}" for n, _ in cmds]
    main: dict[str, int] = {}
    for n, q, c in entries:
        if c:
            continue
        fn = resolve(n)
        main[fn] = main.get(fn, 0) + q
    total = len(commander_lines) + sum(main.values())
    if total != 100:
        notes.append(f"deck has {total} cards (Commander decks need exactly 100)")
    dupes = [n for n, q in main.items() if q > 1 and n not in BASIC_NAMES]
    if dupes:
        notes.append("more than one copy of: " + ", ".join(dupes[:8]) + " (fine only for cards that allow it)")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{slug(deck_name)}.dck"
    lines = ["[metadata]", f"Name={deck_name}", "[Commander]", *commander_lines, "[Main]"]
    lines += [f"{q} {n}" for n, q in main.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, notes
