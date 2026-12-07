"""AI deckbuilder: picks cards from YOUR collection, then a rules checker makes
sure the deck is legal (100 cards, singleton, colour identity, owned cards)."""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path

from .ai import LocalAI

BASIC_FOR = {"W": "Plains", "U": "Island", "B": "Swamp", "R": "Mountain", "G": "Forest"}
BASIC_NAMES = set(BASIC_FOR.values()) | {"Wastes"}
ANY_NUMBER = re.compile(r"a deck can have any number of cards named", re.I)
SYNERGY_WORDS = ["token", "counter", "+1/+1", "sacrifice", "graveyard", "artifact", "enchantment", "instant",
                 "sorcery", "spell", "lifelink", "gain life", "draw", "discard", "flying", "attack", "dies",
                 "landfall", "land", "equipment", "aura", "dragon", "elf", "goblin", "zombie", "vampire",
                 "wizard", "knight", "soldier", "merfolk", "angel", "demon", "spirit", "treasure", "mill",
                 "exile", "copy", "untap", "haste", "+1/+0", "poison", "proliferate", "energy"]


def forge_name(card) -> str:
    """Name format Forge expects in a .dck file."""
    if card["layout"] in ("split",) or (card["layout"] in ("aftermath",)):
        return card["name"]
    return card["front_name"]


def is_land(card) -> bool:
    return "land" in (card["type_line"] or "").lower().split("//")[0]


def in_identity(card, identity: str) -> bool:
    return set(card["color_identity"] or "") <= set(identity)


def roles(card) -> list[str]:
    return [r for r in (card["roles"] or "").split(",") if r]


# ---------------------------------------------------------------------------
# Commander suggestions
# ---------------------------------------------------------------------------

def pool_for(commander, owned: list) -> list:
    ident = commander["color_identity"] or ""
    return [c for c in owned if c["commander_legal"] and in_identity(c, ident)
            and c["oracle_id"] != commander["oracle_id"]]


def synergy(card, commander) -> float:
    ctext = ((commander["oracle_text"] or "") + " " + (commander["type_line"] or "")).lower()
    text = ((card["oracle_text"] or "") + " " + (card["type_line"] or "")).lower()
    return sum(1.0 for w in SYNERGY_WORDS if w in ctext and w in text)


def suggest_commanders(owned: list, limit: int = 10) -> list[dict]:
    out = []
    for c in owned:
        if not (c["can_be_commander"] and c["commander_legal"]):
            continue
        pool = pool_for(c, owned)
        nonland = [p for p in pool if not is_land(p)]
        cnt = Counter(r for p in nonland for r in roles(p))
        coverage = (min(cnt["ramp"], 10) / 10 + min(cnt["draw"], 10) / 10 +
                    min(cnt["removal"], 8) / 8 + min(cnt["wipe"], 2) / 2) / 4
        syn = sum(min(synergy(p, c), 3) for p in nonland) / max(1, len(nonland))
        score = min(len(nonland), 63) / 63 * 0.6 + coverage * 0.3 + min(syn, 1.5) / 1.5 * 0.1
        out.append({"name": c["name"], "colors": c["color_identity"] or "C", "playable_cards": len(nonland),
                    "lands_owned": len(pool) - len(nonland), "ramp": cnt["ramp"], "draw": cnt["draw"],
                    "removal": cnt["removal"], "wipes": cnt["wipe"], "score": round(score, 3)})
    return sorted(out, key=lambda d: d["score"], reverse=True)[:limit]


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

def _card_line(c) -> str:
    text = re.sub(r"\s+", " ", c["oracle_text"] or "")[:120]
    return f"{c['name']} | {c['mana_cost'] or ''} | {c['type_line']} | roles: {','.join(roles(c)) or '-'} | {text}"


def _heuristic(c, commander) -> float:
    r = set(roles(c))
    s = synergy(c, commander) * 1.5
    s += 2.0 * bool(r & {"ramp", "draw", "removal"}) + 1.5 * ("wipe" in r) + 1.0 * bool(r & {"tutor", "finisher"})
    mv = c["mana_value"] or 0
    s -= max(0, mv - 4) * 0.6
    return s


def build_deck(db, cfg: dict, commander_name: str, hint: str = "", use_ai: bool = True,
               ai: LocalAI | None = None) -> dict:
    dc = cfg["deck"]
    owned = db.owned(free_only=True)  # skip cards already in assembled decks
    commander = next((c for c in owned if c["name"].lower() == commander_name.lower()
                      or c["front_name"].lower() == commander_name.lower()), None)
    if commander is None:
        raise SystemExit(f"You don't own '{commander_name}' (check `python mtg.py commanders`).")
    if not (commander["can_be_commander"] and commander["commander_legal"]):
        raise SystemExit(f"{commander['name']} can't be a commander.")
    pool = pool_for(commander, owned)
    nonland_pool = [c for c in pool if not is_land(c) and c["name"] not in BASIC_NAMES]
    land_pool = [c for c in pool if is_land(c) and c["name"] not in BASIC_NAMES]
    n_lands = dc["lands"]
    n_spells = 99 - n_lands
    if len(nonland_pool) < n_spells:
        print(f"Note: you own only {len(nonland_pool)} non-land cards in these colours; "
              f"the deck will use extra basic lands to reach 100.")

    ranked = sorted(nonland_pool, key=lambda c: _heuristic(c, commander), reverse=True)
    by_name = {c["name"].lower(): c for c in nonland_pool}
    picks: list[dict] = []
    strategy = "Heuristic build (no AI): best role cards and synergy first."

    if use_ai and len(nonland_pool) > n_spells:
        ai = ai or LocalAI(cfg)
        ai.check()
        shortlist = ranked[:dc["max_candidates_for_ai"]]
        batch = dc.get("ai_batch_size", 20)
        system = ("You are an expert Magic: The Gathering Commander deckbuilder. You may ONLY choose cards from "
                  "the candidate list, using their exact names. Answer with JSON only.")
        chosen_names: set[str] = set()
        rounds = 0
        while len(picks) < n_spells and rounds < math.ceil(n_spells / batch) + 2:
            rounds += 1
            remaining = [c for c in shortlist if c["name"].lower() not in chosen_names]
            if not remaining:
                break
            want = min(batch, n_spells - len(picks))
            first = not picks
            have = Counter(r for p in picks for r in roles(p["card"]))
            user = (
                f"Commander: {_card_line(commander)}\n"
                + (f"Player's request: {hint}\n" if hint else "")
                + ("" if first else f"Deck plan: {strategy}\n"
                   f"Already chosen ({len(picks)}): {', '.join(p['card']['name'] for p in picks)}\n"
                   f"Role counts so far: ramp {have['ramp']}, draw {have['draw']}, removal {have['removal']}, "
                   f"wipes {have['wipe']}\n")
                + f"\nThe finished deck needs {n_spells} non-land cards, including about {dc['ramp']} ramp, "
                f"{dc['draw']} card draw, {dc['removal']} removal and {dc['wipes']} board wipes, a sensible mana "
                "curve, cards that support the commander's plan, and a few ways to win.\n"
                f"Now pick exactly {want} MORE cards from the candidates below.\n"
                + ('\nReply as JSON: {"strategy": "2-3 sentences on how the deck wins", '
                   '"picks": [{"name": "exact card name", "why": "short reason"}]}\n' if first else
                   '\nReply as JSON: {"picks": [{"name": "exact card name", "why": "short reason"}]}\n')
                + "\nCandidates (name | cost | type | roles | text):\n"
                + "\n".join(_card_line(c) for c in remaining))
            pool_names = {c["name"].lower() for c in remaining}

            def validate(obj, pool_names=pool_names, want=want):
                ps = obj.get("picks")
                if not isinstance(ps, list):
                    return ['"picks" must be a list']
                probs, seen = [], set()
                for p in ps:
                    nm = str(p.get("name", "") if isinstance(p, dict) else p).strip().lower()
                    if nm not in pool_names:
                        probs.append(f"'{nm}' is not in the candidate list (or was already chosen)")
                    elif nm in seen:
                        probs.append(f"'{nm}' picked twice")
                    seen.add(nm)
                if len(seen & pool_names) < max(1, want - 5):
                    probs.append(f"only {len(seen & pool_names)} valid picks; need {want}")
                return probs

            try:
                ans = ai.ask_json(system, user, validate, accept_partial=True)
            except Exception as e:
                print(f"AI problem: {e}")
                break
            if first and ans.get("strategy"):
                strategy = str(ans["strategy"])
            added = 0
            for p in ans.get("picks", []) or []:
                nm = str(p.get("name", "") if isinstance(p, dict) else p).strip().lower()
                if nm in by_name and nm in pool_names and nm not in chosen_names and len(picks) < n_spells:
                    chosen_names.add(nm)
                    picks.append({"card": by_name[nm], "why": (p.get("why", "") if isinstance(p, dict) else "")})
                    added += 1
            print(f"  AI picked {added} cards (total {len(picks)}/{n_spells})")
            if added == 0:
                break
        if len(picks) < n_spells:
            print(f"  Filling the last {n_spells - len(picks)} slots with the rules-based picker.")
    elif len(nonland_pool) <= n_spells:
        strategy = "Uses every playable card you own in these colours."

    picks = fill_spells(picks, ranked, n_spells, dc)
    lands = choose_lands(commander, land_pool, picks, n_lands + (n_spells - len(picks)), dc)
    deck = {"commander": commander["name"], "commander_forge": forge_name(commander),
            "colors": commander["color_identity"] or "", "strategy": strategy,
            "spells": [{"name": p["card"]["name"], "forge": forge_name(p["card"]), "roles": roles(p["card"]),
                        "mv": p["card"]["mana_value"], "why": p["why"]} for p in picks],
            "lands": lands}
    problems = validate_deck(deck, owned, dc)
    if problems:
        print("Deck check warnings:\n  " + "\n  ".join(problems))
    return deck


def fill_spells(picks: list[dict], ranked: list, n: int, dc: dict) -> list[dict]:
    """Top up missing role quotas, then the best remaining cards."""
    chosen = {p["card"]["oracle_id"] for p in picks}
    have = Counter(r for p in picks for r in roles(p["card"]))
    quotas = {"ramp": dc["ramp"], "draw": dc["draw"], "removal": dc["removal"], "wipe": dc["wipes"]}
    for role, want in quotas.items():
        for c in ranked:
            if len(picks) >= n or have[role] >= want:
                break
            if role in roles(c) and c["oracle_id"] not in chosen:
                picks.append({"card": c, "why": f"filled {role} quota"})
                chosen.add(c["oracle_id"])
                have.update(roles(c))
    for c in ranked:
        if len(picks) >= n:
            break
        if c["oracle_id"] not in chosen:
            picks.append({"card": c, "why": "best remaining card"})
            chosen.add(c["oracle_id"])
    return picks


def choose_lands(commander, land_pool: list, picks: list[dict], n: int, dc: dict) -> list[dict]:
    ident = commander["color_identity"] or ""
    useful = []
    for c in land_pool:
        t = (c["oracle_text"] or "").lower()
        produces = any(f"{{{col.lower()}}}" in t for col in ident) or "any color" in t or "search your library" in t
        useful.append((2 if produces else 0) + (1 if roles(c) and "land" in roles(c) else 0) - (1 if "enters tapped" in t else 0))
    nonbasic = [c for _, c in sorted(zip(useful, land_pool), key=lambda t: -t[0])][: max(0, n - max(1, len(ident)) * 4)]
    lands = [{"name": c["name"], "forge": forge_name(c), "qty": 1} for c in nonbasic]
    remaining = n - len(nonbasic)
    if not ident:
        return lands + ([{"name": "Wastes", "forge": "Wastes", "qty": remaining}] if remaining else [])
    pips = Counter()
    for p in picks + [{"card": commander}]:
        for col in ident:
            pips[col] += (p["card"]["mana_cost"] or "").count("{" + col + "}") or 0
    total = sum(pips.values()) or len(ident)
    split = {col: max(1, round(remaining * (pips[col] or 1) / total)) for col in ident}
    while sum(split.values()) > remaining:
        split[max(split, key=split.get)] -= 1
    while sum(split.values()) < remaining:
        split[max(pips, key=pips.get) if pips else ident[0]] += 1
    lands += [{"name": BASIC_FOR[col], "forge": BASIC_FOR[col], "qty": q} for col, q in split.items() if q > 0]
    return lands


def validate_deck(deck: dict, owned: list, dc: dict) -> list[str]:
    owned_by_name = {c["name"]: c for c in owned}
    probs = []
    total = 1 + len(deck["spells"]) + sum(l["qty"] for l in deck["lands"])
    if total != 100:
        probs.append(f"deck has {total} cards, not 100")
    names = [s["name"] for s in deck["spells"]] + [l["name"] for l in deck["lands"] if l["name"] not in BASIC_NAMES]
    for nm, k in Counter(names).items():
        card = owned_by_name.get(nm)
        if k > 1 and not (card and ANY_NUMBER.search(card["oracle_text"] or "")):
            probs.append(f"{nm} appears {k} times")
    for nm in names:
        c = owned_by_name.get(nm)
        if c is None:
            probs.append(f"{nm} is not in your collection")
        elif not set(c["color_identity"] or "") <= set(deck["colors"]):
            probs.append(f"{nm} is outside the commander's colours")
        elif not c["commander_legal"]:
            probs.append(f"{nm} is banned in Commander")
    if not dc.get("assume_basics", True):
        for l in deck["lands"]:
            if l["name"] in BASIC_NAMES:
                have = owned_by_name.get(l["name"])
                if not have or have["qty"] < l["qty"]:
                    probs.append(f"you need {l['qty']} {l['name']} but own {have['qty'] if have else 0}")
    return probs


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")[:60]


def save_deck(deck: dict, folder: Path, name: str) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    deck["deck_name"] = name
    jpath = folder / f"{slug(name)}.json"
    dpath = folder / f"{slug(name)}.dck"
    jpath.write_text(json.dumps(deck, indent=2), encoding="utf-8")
    lines = ["[metadata]", f"Name={name}", "[Commander]", f"1 {deck['commander_forge']}", "[Main]"]
    lines += [f"1 {s['forge']}" for s in deck["spells"]]
    lines += [f"{l['qty']} {l['forge']}" for l in deck["lands"]]
    dpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    md = [f"# {name}", f"Commander: **{deck['commander']}**", "", deck["strategy"], "",
          "| Card | Roles | MV | Why |", "|---|---|---|---|"]
    md += [f"| {s['name']} | {', '.join(s['roles'])} | {s['mv'] or 0:g} | {s['why']} |" for s in deck["spells"]]
    n_land = sum(l["qty"] for l in deck["lands"])
    md += ["", f"## Lands ({n_land})", "| Qty | Land | From |", "|---|---|---|"]
    md += [f"| {l['qty']} | {l['name']} | {'basic land' if l['name'] in BASIC_NAMES else 'your collection'} |"
           for l in deck["lands"]]
    md += ["", f"**Total: 1 commander + {len(deck['spells'])} spells + {n_land} lands = "
               f"{1 + len(deck['spells']) + n_land} cards**"]
    (folder / f"{slug(name)}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return jpath, dpath
