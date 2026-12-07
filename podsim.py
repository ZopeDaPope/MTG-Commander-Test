#!/usr/bin/env python3
"""
podsim.py - run your Commander deck through 4-player pods against a gauntlet
using Forge's headless AI simulator, then report sample-size-aware win rates.

Pure standard library (Python 3.9+). Forge itself needs Java.

Typical use:
    python podsim.py run    --forge "java -Xmx3g -jar /path/forge-gui-desktop-jar-with-dependencies.jar" \
                            --deck decks/my_deck.dck --gauntlet gauntlet/ --out runs/my_deck_v1
    python podsim.py report --out runs/my_deck_v1

How pods are scheduled:
    Every combination of 3 gauntlet decks is played with your deck as the 4th
    seat, so each opponent appears equally often. Rounds are repeated until
    every opponent has been in at least --target pods with you
    (10 gauntlet decks -> 36 pods per opponent per round -> 3 rounds -> 108).
    Seat order is shuffled for every pod.
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASELINE = 0.25  # expected win rate for an average deck in a 4-player pod

# ----------------------------------------------------------------------------
# Deck files
# ----------------------------------------------------------------------------

def deck_name(path: Path) -> str:
    """Name= from the [metadata] block of a Forge .dck file, else the file stem."""
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().lower().startswith("name="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return path.stem


def check_deck(path: Path) -> list[str]:
    """Light sanity checks: has a [Commander] section and ~100 cards."""
    problems = []
    text = path.read_text(encoding="utf-8", errors="replace")
    section, total, has_cmdr = None, 0, False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].lower()
            continue
        if section in ("commander", "main"):
            m = re.match(r"(\d+)\s+", line)
            n = int(m.group(1)) if m else 1
            total += n
            if section == "commander":
                has_cmdr = True
    if not has_cmdr:
        problems.append("no [Commander] section")
    if total != 100:
        problems.append(f"{total} cards (Commander decks need exactly 100)")
    return problems

# ----------------------------------------------------------------------------
# Scheduling
# ----------------------------------------------------------------------------

def build_duel_schedule(gauntlet: list[str], per_opponent: int, seed: int) -> list[dict]:
    """1v1: every gauntlet deck, per_opponent games each, alternating seats."""
    rng = random.Random(seed)
    jobs = []
    for k in range(per_opponent):
        for i, opp in enumerate(sorted(gauntlet)):
            jobs.append({"job": f"d{k:02d}-o{i:04d}", "opponents": [opp],
                         "me_first": k % 2 == 0, "seed": rng.randrange(1 << 30)})
    return jobs


def build_schedule(gauntlet: list[str], target: int, seed: int,
                   games_per_pod: int = 1) -> list[dict]:
    combos = list(itertools.combinations(sorted(gauntlet), 3))
    if not combos:
        sys.exit("Need at least 3 gauntlet decks for 4-player pods.")
    per_round = math.comb(len(gauntlet) - 1, 2)  # pods per opponent per round
    rounds = max(1, math.ceil(target / (per_round * games_per_pod)))
    rng = random.Random(seed)
    jobs = []
    for r in range(rounds):
        for i, combo in enumerate(combos):
            jobs.append({"job": f"r{r:02d}-p{i:04d}", "opponents": list(combo),
                         "seed": rng.randrange(1 << 30)})
    return jobs

# ----------------------------------------------------------------------------
# Running Forge and parsing its output
# ----------------------------------------------------------------------------

GAME_END = re.compile(r"Game\s+(\d+)\s+ended(.*)", re.IGNORECASE)
WINNER = re.compile(r"(.+?)\s+has\s+won", re.IGNORECASE)
SEAT = re.compile(r"Ai\((\d+)\)")
TURN = re.compile(r"Turn\s+(\d+)", re.IGNORECASE)


def parse_forge_output(text: str, seats: list[str]) -> list[dict]:
    """Turn Forge sim stdout into [{winner, turn}] per game.

    Forge prints a line like 'Game 1 ended in 41234 ms. Ai(3)-Narset has won!'
    after each game; the turn number comes from 'Game outcome: Turn N' lines
    in the log. The winner is mapped back to a deck by its Ai(n) seat number,
    falling back to matching the deck name.
    """
    games, last_turn = [], None
    for line in text.splitlines():
        if "outcome" in line.lower():
            t = TURN.search(line)
            if t:
                last_turn = int(t.group(1))
        m = GAME_END.search(line)
        if not m:
            continue
        rest = m.group(2)
        winner = None
        w = WINNER.search(rest)
        if w:
            who = w.group(1)
            s = SEAT.search(who)
            if s and 1 <= int(s.group(1)) <= len(seats):
                winner = seats[int(s.group(1)) - 1]
            else:  # fall back to name matching, longest name first
                for name in sorted(seats, key=len, reverse=True):
                    if name.lower() in who.lower():
                        winner = name
                        break
                if winner is None:
                    winner = "?" + who.strip()
        games.append({"winner": winner, "turn": last_turn})  # winner None = draw
        last_turn = None
    return games


def run_job(job: dict, args, deck_dir: Path, files: dict[str, str],
            me: str, log_dir: Path) -> dict:
    seats = [me] + job["opponents"]
    if "me_first" in job:  # 1v1: alternate who sits first
        seats = seats if job["me_first"] else seats[::-1]
    else:
        random.Random(job["seed"]).shuffle(seats)
    cmd = shlex.split(args.forge, posix=os.name != "nt") + [
        "sim", "-D", str(deck_dir.resolve()),
        "-d", *[files[s] for s in seats],
        "-f", "Commander", "-n", str(args.games_per_pod)]
    if not args.verbose_forge:
        cmd.append("-q")
    started = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=args.timeout, cwd=args.forge_cwd or None)
        out, status = proc.stdout + "\n" + proc.stderr, f"exit {proc.returncode}"
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        status = "timeout"
    (log_dir / f"{job['job']}.log").write_text(out, encoding="utf-8")
    games = parse_forge_output(out, seats)
    return {"job": job["job"], "seats": seats, "games": games, "status": status,
            "expected": args.games_per_pod, "seconds": round(time.time() - started, 1)}


def cmd_run(args) -> None:
    out = Path(args.out)
    deck_dir, log_dir = out / "decks", out / "logs"
    deck_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(exist_ok=True)

    # Stage every deck into one folder (Forge's -D takes a single directory).
    files: dict[str, str] = {}
    my_path = Path(args.deck)
    gauntlet_paths = sorted(Path(args.gauntlet).glob("*.dck"))
    need = 1 if args.mode == "duel" else 3
    if len(gauntlet_paths) < need:
        sys.exit(f"Found {len(gauntlet_paths)} .dck files in {args.gauntlet}; need {need}+.")
    for p in [my_path, *gauntlet_paths]:
        for issue in check_deck(p):
            print(f"warning: {p.name}: {issue}")
        name = deck_name(p)
        if name in files:
            sys.exit(f"Two decks share the name '{name}'. Give each a unique Name= line.")
        staged = ("ME__" if p == my_path else "") + p.name
        shutil.copy(p, deck_dir / staged)
        files[name] = staged
    me = deck_name(my_path)
    gauntlet = [deck_name(p) for p in gauntlet_paths]

    if args.mode == "duel":
        if args.games_per_pod != 1:
            sys.exit("--games-per-pod only applies to pods mode.")
        jobs = build_duel_schedule(gauntlet, args.per_opponent, args.seed)
    else:
        jobs = build_schedule(gauntlet, args.target, args.seed, args.games_per_pod)
    if args.games:  # quick run: a random but evenly spread subset of pods
        rng = random.Random(args.seed)
        first = jobs[0]["job"].split("-")[0]
        first_round = [j for j in jobs if j["job"].split("-")[0] == first]
        rng.shuffle(first_round)
        pool = first_round + [j for j in jobs if j["job"].split("-")[0] != first]
        jobs = pool[:max(1, math.ceil(args.games / args.games_per_pod))]
    results_file = out / "results.jsonl"
    done = set()
    if results_file.exists():
        for line in results_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                done.add(json.loads(line)["job"])
    todo = [j for j in jobs if j["job"] not in done]
    (out / "meta.json").write_text(json.dumps(
        {"me": me, "gauntlet": gauntlet, "target": args.target, "mode": args.mode,
         "per_opponent": args.per_opponent, "games_per_pod": args.games_per_pod, "pods": len(jobs)}, indent=2))

    total_games = len(jobs) * args.games_per_pod
    unit = "1v1 matches" if args.mode == "duel" else "pods"
    print(f"{me} vs {len(gauntlet)} gauntlet decks: {len(jobs)} {unit} x "
          f"{args.games_per_pod} game(s) = {total_games} games; "
          f"{len(done)} pods already done, {len(todo)} to run on {args.workers} worker(s).")
    if args.dry_run:
        print("Example command:", " ".join(shlex.quote(c) for c in
              shlex.split(args.forge) + ["sim", "-D", str(deck_dir.resolve()), "-d", "...", "-f", "Commander", "-n", str(args.games_per_pod)]))
        return

    lock = threading.Lock()
    finished, t0 = 0, time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool, \
            results_file.open("a", encoding="utf-8") as fh:
        futures = [pool.submit(run_job, j, args, deck_dir, files, me, log_dir) for j in todo]
        try:
            for fut in as_completed(futures):
                res = fut.result()
                with lock:
                    fh.write(json.dumps(res) + "\n")
                    fh.flush()
                    finished += 1
                    rate = (time.time() - t0) / finished
                    eta = rate * (len(todo) - finished) / 60
                    mine = sum(g["winner"] == me for g in res["games"])
                    print(f"[{finished}/{len(todo)}] {res['job']} {res['status']} "
                          f"{len(res['games'])}/{res['expected']} games, you won {mine} "
                          f"({res['seconds']}s, ETA {eta:.0f} min)")
                    if not res["games"]:
                        print(f"   no games parsed - check {log_dir / (res['job'] + '.log')}")
        except KeyboardInterrupt:
            print("\nStopping; finished pods are saved. Re-run the same command to resume.")
            pool.shutdown(cancel_futures=True)
            return
    print()
    cmd_report(args)

# ----------------------------------------------------------------------------
# Report
# ----------------------------------------------------------------------------

def wilson(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = wins / n
    den = 1 + z * z / n
    centre = p + z * z / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - spread) / den, (centre + spread) / den


def pct(x: float) -> str:
    return f"{100 * x:5.1f}%"


def cmd_report(args) -> None:
    out = Path(args.out)
    meta = json.loads((out / "meta.json").read_text())
    me, gauntlet = meta["me"], meta["gauntlet"]
    duel = meta.get("mode") == "duel"
    baseline = 0.5 if duel else BASELINE
    rows = [json.loads(l) for l in (out / "results.jsonl").read_text().splitlines() if l.strip()]

    games, draws, incomplete, unknown = [], 0, 0, 0
    for r in rows:
        incomplete += max(0, r["expected"] - len(r["games"]))
        for g in r["games"]:
            if g["winner"] is None:
                draws += 1
            elif g["winner"].startswith("?"):
                unknown += 1
            games.append({"seats": r["seats"], **g})

    n = len(games)
    if n == 0:
        print("No games recorded yet.")
        return
    wins = sum(g["winner"] == me for g in games)
    lo, hi = wilson(wins, n)
    win_turns = [g["turn"] for g in games if g["winner"] == me and g["turn"]]

    lines = []
    p = lines.append
    p(f"=== {me} ===")
    p(f"Games: {n}   Wins: {wins}   Win rate: {pct(wins / n)}   "
      f"95% range: {pct(lo)} - {pct(hi)}   "
      + ("(1v1: an even matchup = 50%)" if duel else "(average 4-player deck = 25%)"))
    verdict = ("above average" if lo > baseline else
               "below average" if hi < baseline else "not clearly different from average yet")
    p(f"Verdict: {verdict}")
    if win_turns:
        p(f"Average winning turn: {sum(win_turns) / len(win_turns):.1f}")
    p(f"Draws: {draws}   Unparsed winners: {unknown}   Games missing (timeouts/crashes): {incomplete}")
    p("")
    p("Per opponent (1v1 games):" if duel else "Per opponent (pods that included this deck):")
    p(f"{'Opponent':40} {'Games':>5} {'Your win':>9} {'Floor':>7} {'Their win':>10} {'Beat you':>9}")
    table = []
    for opp in gauntlet:
        sub = [g for g in games if opp in g["seats"]]
        k = len(sub)
        if not k:
            continue
        my_w = sum(g["winner"] == me for g in sub)
        their_w = sum(g["winner"] == opp for g in sub)
        my_losses = sum(g["winner"] not in (me, None) for g in sub)
        table.append((opp, k, my_w / k, wilson(my_w, k)[0], their_w / k,
                      their_w / my_losses if my_losses else 0.0))
    for opp, k, w, floor, tw, beat in sorted(table, key=lambda t: t[2]):
        p(f"{opp[:40]:40} {k:5d} {pct(w):>9} {pct(floor):>7} {pct(tw):>10} {pct(beat):>9}")
    p("")
    if duel:
        p("Sorted worst matchup first. With only a few games per opponent, single matchups are noisy;")
        p("the overall win rate above is the reliable number.")
    else:
        p("'Beat you' = share of your losses in those pods that this deck won.")
        p("Sorted worst matchup first.")

    if not duel:
        p("")
        p("Whole-pod standings (every deck's win rate across all its pods):")
        standing = []
        for name in [me] + gauntlet:
            sub = [g for g in games if name in g["seats"]]
            w = sum(g["winner"] == name for g in sub)
            if sub:
                standing.append((wilson(w, len(sub))[0], name, w, len(sub)))
        for floor, name, w, k in sorted(standing, reverse=True):
            tag = "  <- you" if name == me else ""
            p(f"  {name[:40]:40} {pct(w / k)} of {k:4d}   floor {pct(floor)}{tag}")

    report = "\n".join(lines)
    print(report)
    (out / "report.txt").write_text(report + "\n", encoding="utf-8")
    with (out / "games.csv").open("w", encoding="utf-8") as fh:
        fh.write("seat1,seat2,seat3,seat4,winner,turn\n")
        for g in games:
            cells = [*g["seats"], g["winner"] or "DRAW", str(g["turn"] or "")]
            fh.write(",".join('"' + c.replace('"', '""') + '"' for c in cells) + "\n")
    print(f"\nSaved {out / 'report.txt'} and {out / 'games.csv'}")

# ----------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run (or resume) a simulation")
    r.add_argument("--forge", required=True,
                   help='command that starts Forge, e.g. "java -Xmx3g -jar forge-gui-desktop-...jar" or "./forge.sh"')
    r.add_argument("--forge-cwd", help="folder to run Forge from (its install folder), if needed")
    r.add_argument("--deck", required=True, help="your deck (.dck)")
    r.add_argument("--gauntlet", required=True, help="folder of opponent .dck files")
    r.add_argument("--out", required=True, help="results folder (reuse it to resume)")
    r.add_argument("--mode", choices=["pods", "duel"], default="pods",
                   help="pods = 4-player games (default); duel = 1v1 against each gauntlet deck")
    r.add_argument("--per-opponent", type=int, default=2, help="duel mode: games against each deck (default 2)")
    r.add_argument("--target", type=int, default=100, help="pods mode: minimum games against each opponent")
    r.add_argument("--games-per-pod", type=int, default=1,
                   help="games per Forge launch; >1 saves JVM start-up time but plays the same seats repeatedly")
    r.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2),
                   help="Forge processes in parallel (each needs ~2-3 GB RAM)")
    r.add_argument("--timeout", type=int, default=1800, help="seconds before a stuck pod is killed")
    r.add_argument("--games", type=int, help="run only about this many games (quick check; less accurate)")
    r.add_argument("--seed", type=int, default=1, help="seat-shuffle seed")
    r.add_argument("--verbose-forge", action="store_true", help="keep full game logs (big files)")
    r.add_argument("--dry-run", action="store_true", help="show the plan without running Forge")
    r.set_defaults(func=cmd_run)

    rep = sub.add_parser("report", help="print the report for a results folder")
    rep.add_argument("--out", required=True)
    rep.set_defaults(func=cmd_report)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
