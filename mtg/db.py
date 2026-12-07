"""Card database (from Scryfall bulk data) and your collection, in one SQLite file."""
from __future__ import annotations

import gzip
import json
import re
import sqlite3
import time
from pathlib import Path

import requests

SCRYFALL_BULK = "https://api.scryfall.com/bulk-data"
HEADERS = {"User-Agent": "mtg-home-collection/1.0", "Accept": "application/json"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,           -- Scryfall printing id
    oracle_id TEXT,
    name TEXT,                     -- full name, e.g. 'Fire // Ice'
    front_name TEXT,               -- name printed on the front face
    set_code TEXT, set_name TEXT, collector_number TEXT, lang TEXT,
    released TEXT,
    type_line TEXT, oracle_text TEXT, mana_cost TEXT, mana_value REAL,
    colors TEXT, color_identity TEXT,
    commander_legal INTEGER,
    can_be_commander INTEGER,
    image_url TEXT,
    price_usd REAL,
    roles TEXT,
    layout TEXT
);
CREATE INDEX IF NOT EXISTS cards_front ON cards(front_name);
CREATE INDEX IF NOT EXISTS cards_oracle ON cards(oracle_id);

CREATE TABLE IF NOT EXISTS collection (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT,                  -- printing id (may be a best guess)
    oracle_id TEXT,
    name TEXT,
    printing_confident INTEGER,
    source TEXT,                   -- photo file name, or 'manual'
    added_at TEXT
);
CREATE TABLE IF NOT EXISTS deck_cards (
    deck TEXT, oracle_id TEXT, name TEXT, qty INTEGER
);
CREATE TABLE IF NOT EXISTS pending (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    crop_file TEXT, source TEXT, ocr_text TEXT, guesses TEXT, added_at TEXT
);
"""

# ---------------------------------------------------------------------------
# Role tagging from rules text. Simple and transparent on purpose; the AI
# sees these tags but also reads the card text itself.
# ---------------------------------------------------------------------------
ROLE_PATTERNS = {
    "ramp": [r"\badd \{", r"add (one|two|three) mana", r"search your library for (a|up to \w+) basic land",
             r"search your library for (a|up to \w+) land", r"put (a|up to \w+) land cards? .* onto the battlefield",
             r"you may play (an )?additional land"],
    "draw": [r"\bdraws? (a|two|three|four|x|that many) cards?", r"\bdraw cards? equal",
             r"look at the top .* put .* into your hand", r"exile the top .* you may (play|cast)"],
    "removal": [r"destroy target", r"exile target (?!card)", r"deals? \S+ damage to (target|any target|each opponent)",
                r"return target (creature|nonland permanent|permanent) to its owner's hand", r"counter target",
                r"target (creature|player) (gets|sacrifices)", r"fights? target"],
    "wipe": [r"destroy all", r"exile all", r"all creatures get -", r"each creature", r"return all .* to their owners' hands",
             r"deals? \S+ damage to each creature"],
    "tutor": [r"search your library for (a|an) (card|creature|artifact|enchantment|instant|sorcery)"],
    "protection": [r"\bhexproof\b", r"\bindestructible\b", r"protection from", r"\bshroud\b", r"phase out"],
    "recursion": [r"return .* from your graveyard", r"return target .* card from your graveyard"],
    "token_maker": [r"create (a|an|two|three|x|\w+) .*tokens?"],
    "finisher": [r"you win the game", r"each opponent loses", r"double strike", r"extra combat", r"infect"],
}


def tag_roles(type_line: str, text: str) -> list[str]:
    t = (text or "").lower()
    tl = (type_line or "").lower()
    roles = []
    if "land" in tl.split("//")[0]:
        roles.append("land")
        return roles
    for role, pats in ROLE_PATTERNS.items():
        if any(re.search(p, t) for p in pats):
            roles.append(role)
    if "creature" in tl:
        roles.append("creature")
    return roles


class DB:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.conn = sqlite3.connect(data_dir / "mtg.sqlite")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._names = None

    # ------------------------------------------------------------------ cards
    def card_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]

    def download_scryfall(self, kind: str = "default_cards") -> Path:
        """Download Scryfall's bulk file (all printings, several hundred MB)."""
        resp = requests.get(SCRYFALL_BULK, headers=HEADERS, timeout=60)
        meta = resp.json()
        items = meta.get("data", []) if isinstance(meta, dict) else []
        entry = next((d for d in items if d.get("type") == kind), None)
        if entry is None:
            raise SystemExit(f"Scryfall didn't list '{kind}'. Status {resp.status_code}. Reply was:\n"
                             f"{json.dumps(meta, indent=2)[:1500]}")
        url = entry.get("download_uri") or entry.get("download_url") or entry.get("jsonl_download_uri")
        if not url and entry.get("uri"):  # list entries may be summaries; fetch the full object
            full = requests.get(entry["uri"], headers=HEADERS, timeout=60).json()
            entry = {**entry, **full}
            url = entry.get("download_uri") or entry.get("download_url") or entry.get("jsonl_download_uri")
        if not url:
            raise SystemExit("Couldn't find a download link in Scryfall's reply:\n"
                             f"{json.dumps(entry, indent=2)[:1500]}\n"
                             "Workaround: download 'Default Cards' from https://scryfall.com/docs/api/bulk-data "
                             "and run:  python mtg.py update-cards --file PATH_TO_FILE.json")
        dest = self.data_dir / ("scryfall-" + kind + (".jsonl.gz" if url.endswith(".gz") else
                                                      ".jsonl" if url.endswith(".jsonl") else ".json"))
        size = entry.get("size") or entry.get("compressed_size") or 0
        print(f"Downloading {url} ({size / 1e6:.0f} MB)...")
        with requests.get(url, headers=HEADERS, stream=True, timeout=600) as r:
            r.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in r.iter_content(1 << 20):
                    fh.write(chunk)
        return dest

    def import_scryfall(self, bulk_file: Path) -> int:
        """Load a Scryfall bulk JSON file into the cards table."""
        rows = []
        for card in _iter_bulk(bulk_file):
            if card.get("layout") in ("token", "double_faced_token", "emblem", "art_series", "vanguard", "scheme", "planar"):
                continue
            if card.get("set_type") in ("memorabilia", "token"):
                continue
            faces = card.get("card_faces") or []
            front = faces[0] if faces else card
            text = card.get("oracle_text") or "\n//\n".join(f.get("oracle_text", "") for f in faces)
            type_line = card.get("type_line") or front.get("type_line", "")
            img = (card.get("image_uris") or front.get("image_uris") or {}).get("small", "")
            legal = card.get("legalities", {}).get("commander") == "legal"
            front_type = (front.get("type_line") or type_line).lower()
            can_cmd = int(("legendary" in front_type and "creature" in front_type)
                          or "can be your commander" in (text or "").lower())
            price = card.get("prices", {}).get("usd") or card.get("prices", {}).get("usd_foil")
            rows.append((
                card["id"], card.get("oracle_id") or front.get("oracle_id"), card["name"],
                front.get("name", card["name"]), card.get("set"), card.get("set_name"),
                card.get("collector_number"), card.get("lang"), card.get("released_at"),
                type_line, text, card.get("mana_cost") or front.get("mana_cost", ""), card.get("cmc", 0),
                "".join(card.get("colors") or front.get("colors") or []),
                "".join(card.get("color_identity") or []), int(legal), can_cmd, img,
                float(price) if price else None, ",".join(tag_roles(type_line, text)),
                card.get("layout", "normal"),
            ))
        with self.conn:
            self.conn.execute("DELETE FROM cards")
            self.conn.executemany(f"INSERT OR REPLACE INTO cards VALUES ({','.join('?' * 21)})", rows)
        self._names = None
        return len(rows)

    def names(self) -> list[str]:
        """Every distinct front-face name (what OCR reads off the card)."""
        if self._names is None:
            self._names = [r[0] for r in self.conn.execute(
                "SELECT DISTINCT front_name FROM cards WHERE lang='en'")]
        return self._names

    def printings(self, front_name: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM cards WHERE front_name=? AND lang='en' ORDER BY released", (front_name,)).fetchall()

    def card_by_name(self, name: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM cards WHERE (name=? OR front_name=?) AND lang='en' ORDER BY released DESC LIMIT 1",
            (name, name)).fetchone()

    def card_by_id(self, scryfall_id: str):
        return self.conn.execute("SELECT * FROM cards WHERE id=?", (scryfall_id.strip(),)).fetchone()

    def card_by_set(self, set_code: str, number: str):
        return self.conn.execute("SELECT * FROM cards WHERE set_code=? AND collector_number=? LIMIT 1",
                                 (set_code.strip().lower(), number.strip())).fetchone()

    def import_csv(self, path: Path, replace: bool = True) -> tuple[int, list[str]]:
        """Import a collection export (ManaBox, Moxfield, Archidekt, ...).
        Matches by Scryfall ID, then set + collector number, then name.
        With replace=True, cards from earlier CSV imports are removed first, so
        you can re-import your whole updated collection any time. Scanned and
        manually added cards are kept."""
        import csv
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t") if text else csv.excel
        rows = list(csv.DictReader(text.splitlines(), dialect=dialect))
        if not rows:
            return 0, ["file is empty"]

        def col(*names):
            keys = {k.lower().strip(): k for k in rows[0].keys() if k}
            for n in names:
                if n in keys:
                    return keys[n]
            return None
        c_id = col("scryfall id", "scryfall_id", "scryfallid", "id: scryfall")
        c_name = col("name", "card name", "card")
        c_set = col("set code", "edition code", "set", "edition")
        c_num = col("collector number", "collector_number", "card number", "number")
        c_qty = col("quantity", "count", "qty", "amount")
        if not (c_id or c_name):
            return 0, ["couldn't find a 'Scryfall ID' or 'Name' column"]
        added, missing = 0, []
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        source = f"csv:{path.name}"
        new_rows = []
        for r in rows:
            card = None
            if c_id and r.get(c_id):
                card = self.card_by_id(r[c_id])
            if card is None and c_set and c_num and r.get(c_set) and r.get(c_num):
                card = self.card_by_set(r[c_set], r[c_num])
            if card is None and c_name and r.get(c_name):
                card = self.card_by_name(r[c_name].strip())
            label = (r.get(c_name) or r.get(c_id) or "?").strip() if (c_name or c_id) else "?"
            if card is None:
                missing.append(label)
                continue
            try:
                qty = int(float(r.get(c_qty) or 1)) if c_qty else 1
            except ValueError:
                qty = 1
            for _ in range(max(qty, 0)):
                new_rows.append((card["id"], card["oracle_id"], card["name"], 1, source, stamp))
            added += max(qty, 0)
        with self.conn:
            if replace:
                self.conn.execute("DELETE FROM collection WHERE source LIKE 'csv:%'")
            self.conn.executemany(
                "INSERT INTO collection (card_id, oracle_id, name, printing_confident, source, added_at) "
                "VALUES (?,?,?,?,?,?)", new_rows)
        return added, missing

    # ------------------------------------------------------------- collection
    def add_to_collection(self, card: sqlite3.Row, source: str, printing_confident: bool) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO collection (card_id, oracle_id, name, printing_confident, source, added_at) "
                "VALUES (?,?,?,?,?,?)",
                (card["id"], card["oracle_id"], card["name"], int(printing_confident), source,
                 time.strftime("%Y-%m-%d %H:%M:%S")))

    def remove_from_collection(self, name: str) -> bool:
        row = self.conn.execute("SELECT row_id FROM collection WHERE name=? ORDER BY row_id DESC LIMIT 1",
                                (name,)).fetchone()
        if not row:
            return False
        with self.conn:
            self.conn.execute("DELETE FROM collection WHERE row_id=?", (row[0],))
        return True

    def owned(self, free_only: bool = False, except_deck: str | None = None) -> list[dict]:
        """One entry per distinct card you own, with quantity and gameplay data.
        free_only=True subtracts copies already put into assembled decks
        (except the deck named in except_deck)."""
        rows = [dict(r) for r in self.conn.execute("""
            SELECT c.*, COUNT(col.row_id) AS qty
            FROM collection col JOIN cards c ON c.id = col.card_id
            GROUP BY c.oracle_id ORDER BY c.name""")]
        if not free_only:
            return rows
        used = {r[0]: r[1] for r in self.conn.execute(
            "SELECT oracle_id, SUM(qty) FROM deck_cards WHERE deck != ? GROUP BY oracle_id", (except_deck or "",))}
        out = []
        for r in rows:
            left = r["qty"] - used.get(r["oracle_id"], 0)
            if left > 0:
                r["qty"] = left
                out.append(r)
        return out

    # ------------------------------------------------------- assembled decks
    def assemble(self, deck_name: str, cards: list[tuple[str, int]]) -> list[str]:
        """Mark cards as being in a physical deck. Returns problems (cards you
        don't have free copies of); those are still recorded."""
        free = {r["name"].lower(): r for r in self.owned(free_only=True, except_deck=deck_name)}
        free.update({r["front_name"].lower(): r for r in free.values()})
        problems, rows = [], []
        for name, qty in cards:
            r = free.get(name.lower())
            if r is None:
                problems.append(f"{name}: no free copy in your collection")
                card = self.card_by_name(name)
                if card is None:
                    continue
                rows.append((deck_name, card["oracle_id"], card["name"], qty))
            else:
                if r["qty"] < qty:
                    problems.append(f"{name}: need {qty}, only {r['qty']} free")
                rows.append((deck_name, r["oracle_id"], r["name"], qty))
        with self.conn:
            self.conn.execute("DELETE FROM deck_cards WHERE deck=?", (deck_name,))
            self.conn.executemany("INSERT INTO deck_cards VALUES (?,?,?,?)", rows)
        return problems

    def disassemble(self, deck_name: str) -> int:
        with self.conn:
            return self.conn.execute("DELETE FROM deck_cards WHERE deck=?", (deck_name,)).rowcount

    def assembled_decks(self) -> list[tuple[str, int]]:
        return self.conn.execute(
            "SELECT deck, SUM(qty) FROM deck_cards GROUP BY deck ORDER BY deck").fetchall()

    def collection_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute("""
            SELECT col.row_id, col.name, c.set_name, c.collector_number, c.price_usd,
                   col.printing_confident, col.source, col.added_at
            FROM collection col LEFT JOIN cards c ON c.id = col.card_id ORDER BY col.name""").fetchall()

    # ---------------------------------------------------------------- pending
    def add_pending(self, crop_file: str, source: str, ocr_text: str, guesses: list) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO pending (crop_file, source, ocr_text, guesses, added_at) VALUES (?,?,?,?,?)",
                              (crop_file, source, ocr_text, json.dumps(guesses), time.strftime("%Y-%m-%d %H:%M:%S")))

    def pending(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM pending ORDER BY row_id").fetchall()

    def resolve_pending(self, row_id: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM pending WHERE row_id=?", (row_id,))


def _iter_bulk(path: Path):
    """Stream a Scryfall bulk file without loading it all into memory.
    Handles .json (array), .jsonl (one card per line) and gzip-compressed versions."""
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        first = fh.read(1)
    if first == "[":
        with opener(path, "rt", encoding="utf-8") as fh:
            lines = iter(fh)
            ok = True
            buffered = []
            for line in lines:
                line = line.strip().rstrip(",")
                if line in ("[", "]", ""):
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, list):
                        buffered.extend(obj)
                    else:
                        buffered.append(obj)
                except json.JSONDecodeError:
                    ok = False
                    break
                if len(buffered) >= 1000:
                    yield from buffered
                    buffered = []
            if ok:
                yield from buffered
                return
        with opener(path, "rt", encoding="utf-8") as fh:  # not one-card-per-line: full load
            yield from json.load(fh)
        return
    with opener(path, "rt", encoding="utf-8") as fh:  # JSON Lines
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)
