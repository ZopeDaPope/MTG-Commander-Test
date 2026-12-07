"""Download EDHREC 'average deck' lists for the gauntlet commanders and save
them as Forge .dck files (run on your own PC; it needs internet)."""
from __future__ import annotations

import re
import time
from pathlib import Path

import requests

from .builder import BASIC_FOR, forge_name, slug as file_slug

EDHREC = "https://json.edhrec.com/pages/average-decks/{slug}.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (mtg-home-gauntlet)", "Accept": "application/json"}

# Casual commanders with the best win rates on Playgroup.gg (365-day, all-time
# and 90-day tier lists), strongest first. A few spares are included in case
# EDHREC has no average deck for some; `gauntlet` stops once it has enough.
DEFAULT_COMMANDERS = [
    # S tier
    "Narset, Enlightened Master", "Rhoda, Geist Avenger", "Azami, Lady of Scrolls", "Vorinclex",
    "Timin, Youthful Geist", "Hidetsugu and Kairi", "Zirilan of the Claw", "Endrek Sahr, Master Breeder",
    "Ashling, Rekindled", "Katara, Waterbending Master", "Nissa, Leyline Tamer", "Ureni, the Song Unending",
    "Edric, Spymaster of Trest", "Wyleth, Soul of Steel",
    # A tier
    "Sergeant John Benton", "Leonardo da Vinci", "Dack Fayden, Helping Hand", "Jhoira, Weatherlight Captain",
    "Monk Gyatso", "Imoti, Celebrant of Bounty", "Prismari, the Inspiration", "Omnath, Locus of the Roil",
    "Winota, Joiner of Forces", "Prossh, Skyraider of Kher", "Maelstrom Wanderer", "Teysa, Opulent Oligarch",
    "Commodore Guff", "Vnwxt, Verbose Host", "Muxus, Goblin Grandee", "Elminster", "Vihaan, Goldwaker",
    "Tellah, Great Sage",
    # top of B tier, mostly with thousands of games
    "Atla Palani, Nest Tender", "Prosper, Tome-Bound", "Zhulodok, Void Gorger", "Koma, Cosmos Serpent",
    "Smaug the Impenetrable", "Roxanne, Starfall Savant", "Kykar, Wind's Fury", "Jaws, Relentless Predator",
    "Elenda, the Dusk Rose", "Tevesh Szat, Doom of Fools", "Purphoros, God of the Forge",
    "Omnath, Locus of Creation", "Sisay, Weatherlight Captain", "Esika, God of the Tree", "General Tazri",
    "Orah, Skyclave Hierophant", "Smaug, Wicked Worm", "Carth the Lion",
    # spares
    "Rograkh, Son of Rohgahh", "Storm, Force of Nature", "Abby, Merciless Soldier", "The Watcher in the Water",
    "Candlekeep Sage", "Mister Negative",
]


def edhrec_slug(name: str) -> str:
    front = name.split("//")[0].strip().lower()
    front = re.sub(r"['’,.!]", "", front)
    return re.sub(r"[^a-z0-9]+", "-", front).strip("-")


def fetch_average_deck(name: str) -> list[tuple[str, int]]:
    r = requests.get(EDHREC.format(slug=edhrec_slug(name)), headers=HEADERS, timeout=30)
    if r.status_code == 404:
        raise LookupError("EDHREC has no average deck for this name")
    r.raise_for_status()
    data = r.json()
    cards: list[tuple[str, int]] = []
    deck = data.get("deck") or {}
    groups = deck.get("cards") if isinstance(deck, dict) else None
    if isinstance(groups, dict):
        for pairs in groups.values():
            for p in pairs:
                if isinstance(p, (list, tuple)) and p:
                    cards.append((str(p[0]), int(p[1]) if len(p) > 1 else 1))
                elif isinstance(p, str):
                    m = re.match(r"(\d+)\s+(.+)", p)
                    cards.append((m.group(2), int(m.group(1))) if m else (p, 1))
    elif isinstance(deck, list):  # older format: ["1 Sol Ring", ...]
        for line in deck:
            m = re.match(r"(\d+)\s+(.+)", str(line))
            if m:
                cards.append((m.group(2), int(m.group(1))))
    if not cards:  # last resort: the page's display lists
        for cl in data.get("container", {}).get("json_dict", {}).get("cardlists", []):
            for cv in cl.get("cardviews", []):
                if cv.get("name"):
                    cards.append((cv["name"], 1))
    if not cards:
        raise LookupError("couldn't read a card list from EDHREC's reply")
    return cards


def build_gauntlet(db, out_dir: Path, commanders: list[str], count: int | None = None,
                   replace_old: bool = True) -> list[str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    old = list(out_dir.glob("*.dck"))
    if old and replace_old:  # keep previous gauntlet decks, but out of the way
        archive = out_dir / "old"
        archive.mkdir(exist_ok=True)
        for f in old:
            f.replace(archive / f.name)
        print(f"  (moved {len(old)} previous gauntlet decks to {archive.name}/)")
    made = []
    for name in commanders:
        if count and len(made) >= count:
            break
        cmd = db.card_by_name(name)
        if cmd is None:
            print(f"  ✗ {name}: not found in the card database (check spelling / run update-cards)")
            continue
        try:
            raw = fetch_average_deck(cmd["front_name"])
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            continue
        lines, unknown, total = [], [], 0
        seen = set()
        for card_name, qty in raw:
            if card_name.lower() in (cmd["name"].lower(), cmd["front_name"].lower()):
                continue
            card = db.card_by_name(card_name)
            if card is None:
                unknown.append(card_name)
                continue
            fn = forge_name(card)
            if fn in seen and card["name"] not in BASIC_FOR.values():
                continue
            seen.add(fn)
            lines.append((fn, qty))
            total += qty
        # Make it exactly 99 cards: add/remove basics of the commander's colours.
        ident = cmd["color_identity"] or ""
        basics = [BASIC_FOR[c] for c in ident if c in BASIC_FOR] or ["Wastes"]
        k = 0
        while total < 99:
            b = basics[k % len(basics)]
            idx = next((i for i, (n, _) in enumerate(lines) if n == b), None)
            if idx is None:
                lines.append((b, 1))
            else:
                lines[idx] = (b, lines[idx][1] + 1)
            total += 1
            k += 1
        while total > 99:
            idx = max((i for i, (n, q) in enumerate(lines) if n in basics and q > 0),
                      key=lambda i: lines[i][1], default=None)
            if idx is None:
                lines.pop()
            else:
                lines[idx] = (lines[idx][0], lines[idx][1] - 1)
            total = sum(q for _, q in lines)
        lines = [(n, q) for n, q in lines if q > 0]
        deck_name = f"Gauntlet - {cmd['front_name']}"
        text = ["[metadata]", f"Name={deck_name}", "[Commander]", f"1 {forge_name(cmd)}", "[Main]"]
        text += [f"{q} {n}" for n, q in lines]
        path = out_dir / f"{file_slug(cmd['front_name'])}.dck"
        path.write_text("\n".join(text) + "\n", encoding="utf-8")
        note = f" ({len(unknown)} unknown cards skipped: {', '.join(unknown[:4])})" if unknown else ""
        print(f"  ✓ {cmd['name']}: {1 + sum(q for _, q in lines)} cards -> {path.name}{note}")
        made.append(str(path))
        time.sleep(1.0)  # be polite to EDHREC
    return made
