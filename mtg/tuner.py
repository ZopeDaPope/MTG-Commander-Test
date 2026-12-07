"""Simulate -> let the AI read the results -> swap cards -> simulate again.
Keeps a version only if it actually wins more often than the best so far."""
from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

from .ai import LocalAI
from .builder import (BASIC_NAMES, _card_line, _heuristic, forge_name, is_land, pool_for, roles, save_deck,
                      slug, validate_deck)
from .config import ROOT


def simulate(dck: Path, out: Path, cfg: dict, target: int, games: int | None = None) -> dict:
    cmd = [sys.executable, str(ROOT / "podsim.py"), "run", "--forge", cfg["forge_cmd"],
           "--deck", str(dck), "--gauntlet", str(ROOT / cfg["gauntlet_dir"]), "--out", str(out),
           "--target", str(target), "--workers", str(cfg["sim_workers"]),
           "--mode", cfg.get("sim_mode", "pods"), "--per-opponent", str(cfg.get("games_per_opponent", 2))]
    if cfg.get("forge_cwd"):
        cmd += ["--forge-cwd", cfg["forge_cwd"]]
    if games:
        cmd += ["--games", str(games)]
    print("Simulating:", dck.name)
    subprocess.run(cmd, check=True)
    return read_results(out)


def read_results(out: Path) -> dict:
    meta = json.loads((out / "meta.json").read_text())
    me = meta["me"]
    games = [g for line in (out / "results.jsonl").read_text().splitlines() if line.strip()
             for g in json.loads(line)["games"]]
    n = len(games)
    w = sum(g["winner"] == me for g in games)
    report = (out / "report.txt").read_text() if (out / "report.txt").exists() else ""
    return {"games": n, "wins": w, "rate": w / n if n else 0.0, "report": report}


def better(new: dict, old: dict, min_z: float) -> tuple[bool, float]:
    """Two-proportion z-score of new vs old win rate."""
    p1, n1, p2, n2 = new["rate"], new["games"], old["rate"], old["games"]
    if not n1 or not n2:
        return False, 0.0
    p = (new["wins"] + old["wins"]) / (n1 + n2)
    se = math.sqrt(max(p * (1 - p) * (1 / n1 + 1 / n2), 1e-12))
    z = (p1 - p2) / se
    return z > min_z, z


def tune(db, cfg: dict, deck_json: Path, rounds: int, swaps: int, target: int, min_z: float) -> None:
    deck = json.loads(deck_json.read_text(encoding="utf-8"))
    base_name = deck.get("deck_name", deck_json.stem)
    folder = deck_json.parent
    runs = ROOT / "runs" / slug(base_name)
    owned = db.owned(free_only=True, except_deck=base_name)
    commander = next(c for c in owned if c["name"] == deck["commander"])
    pool = [c for c in pool_for(commander, owned) if not is_land(c) and c["name"] not in BASIC_NAMES]
    by_name = {c["name"].lower(): c for c in pool}
    ai = LocalAI(cfg)
    ai.check()
    log_path = runs / "tune_log.json"
    runs.mkdir(parents=True, exist_ok=True)
    log = json.loads(log_path.read_text()) if log_path.exists() else []

    best_deck = deck
    best = simulate(folder / f"{slug(base_name)}.dck", runs / "v0", cfg, target)
    print(f"v0: {best['rate']:.1%} over {best['games']} games")
    log.append({"version": 0, "rate": best["rate"], "games": best["games"], "kept": True})

    for v in range(1, rounds + 1):
        in_deck = {s["name"].lower() for s in best_deck["spells"]}
        bench = sorted((c for c in pool if c["name"].lower() not in in_deck),
                       key=lambda c: _heuristic(c, commander), reverse=True)[:150]
        if not bench:
            print("No unused cards left in your collection to try. Stopping.")
            break
        deck_lines = "\n".join(f"{s['name']} | roles: {','.join(s['roles']) or '-'} | mv {s['mv'] or 0:g}"
                               for s in best_deck["spells"])
        user = (f"Commander: {_card_line(commander)}\nDeck plan: {best_deck['strategy']}\n\n"
                f"Simulation results of the current deck ({'1v1 games, an even matchup is 50%' if cfg.get('sim_mode') == 'duel' else '4-player pods, average deck wins 25%'}):\n{best['report']}\n\n"
                f"Current non-land cards:\n{deck_lines}\n\n"
                f"Unused cards the player owns (name | cost | type | roles | text):\n"
                + "\n".join(_card_line(c) for c in bench)
                + f"\n\nSuggest up to {swaps} swaps that should raise the win rate, focusing on the matchups "
                "it loses most. Each swap removes one current card and adds one unused card. Keep ramp, "
                'draw and removal counts healthy.\nReply as JSON: {"reasoning": "short", '
                '"swaps": [{"out": "card in deck", "in": "unused card", "why": "short"}]}')

        def validate(obj):
            probs = []
            ins = set()
            for s in obj.get("swaps", []) or []:
                o, i = str(s.get("out", "")).lower(), str(s.get("in", "")).lower()
                if o not in in_deck:
                    probs.append(f"'{o}' is not in the deck")
                if i not in by_name or i in in_deck:
                    probs.append(f"'{i}' is not an unused card from the list")
                if i in ins:
                    probs.append(f"'{i}' added twice")
                ins.add(i)
            if not obj.get("swaps"):
                probs.append("no swaps given")
            return probs

        ans = ai.ask_json("You are an expert Commander deck tuner. Only use cards from the given lists. JSON only.",
                          user, validate)
        new = json.loads(json.dumps(best_deck))
        applied = []
        for s in ans["swaps"][:swaps]:
            o, i = s["out"].lower(), s["in"].lower()
            idx = next((k for k, x in enumerate(new["spells"]) if x["name"].lower() == o), None)
            if idx is None or i not in by_name:
                continue
            c = by_name[i]
            new["spells"][idx] = {"name": c["name"], "forge": forge_name(c), "roles": roles(c),
                                  "mv": c["mana_value"], "why": s.get("why", "tuning swap")}
            applied.append(f"-{s['out']} +{c['name']}")
        problems = validate_deck(new, owned, cfg["deck"])
        if problems or not applied:
            print(f"v{v}: swaps rejected ({'; '.join(problems) or 'none valid'})")
            continue
        name_v = f"{base_name} v{v}"
        _, dck = save_deck(new, folder, name_v)
        res = simulate(dck, runs / f"v{v}", cfg, target)
        keep, z = better(res, best, min_z)
        print(f"v{v}: {res['rate']:.1%} over {res['games']} games (best {best['rate']:.1%}, z={z:+.2f}) "
              f"-> {'KEPT' if keep else 'discarded'}\n   swaps: {', '.join(applied)}")
        log.append({"version": v, "rate": res["rate"], "games": res["games"], "z": round(z, 2),
                    "kept": keep, "swaps": applied, "ai_reasoning": ans.get("reasoning", "")})
        log_path.write_text(json.dumps(log, indent=2))
        if keep:
            best, best_deck = res, new
    print(f"\nBest version: {best_deck.get('deck_name', base_name)} at {best['rate']:.1%}. Log: {log_path}")
