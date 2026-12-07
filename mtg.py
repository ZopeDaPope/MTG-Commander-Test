#!/usr/bin/env python3
"""MTG collection scanner + local-AI Commander deckbuilder + simulator.

  python mtg.py web                       open the app in your browser (same as start.bat)
  python mtg.py doctor                    check that everything is installed and set up
  python mtg.py setup-forge "C:/Forge"    point the program at your Forge folder
  python mtg.py update-cards              download/refresh the Scryfall card database
  python mtg.py import-csv FILE.csv       import a ManaBox / Moxfield / Archidekt export
  python mtg.py scan                      identify every photo in scans/inbox
  python mtg.py review                    confirm cards the scanner wasn't sure about
  python mtg.py add "Sol Ring" [--qty 2]  add cards by hand
  python mtg.py remove "Sol Ring"
  python mtg.py collection [--csv FILE]   list what you own
  python mtg.py commanders                which of your legends you can build best
  python mtg.py import-deck list.txt      turn a pasted decklist (Moxfield, Archidekt, ManaBox...) into a Forge deck
  python mtg.py build "Atog" [--hint "artifact sacrifice"] [--no-ai]
  python mtg.py assemble decks/Atog.json  you built it for real: its cards are taken out of the free pool
  python mtg.py decks                     list assembled decks
  python mtg.py disassemble "Atog"        took it apart: cards go back into the free pool
  python mtg.py gauntlet                  download the 50 opponent decks (EDHREC average decks)
  python mtg.py simulate decks/Atog.dck   test a deck (1v1 vs every opponent by default)
  python mtg.py tune decks/Atog.json [--rounds 3]   AI tunes the deck using simulations
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
from pathlib import Path

from mtg import config
from mtg.db import DB


def open_image(path: str) -> None:
    try:
        if os.name == "nt":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.run(["open", path])
        else:
            subprocess.run(["xdg-open", path])
    except Exception:
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("web")
    sub.add_parser("doctor")
    sf = sub.add_parser("setup-forge")
    sf.add_argument("folder", help="the folder Forge is installed in")
    u = sub.add_parser("update-cards")
    u.add_argument("--file", help="use an already-downloaded Scryfall bulk JSON file")
    ic = sub.add_parser("import-csv")
    ic.add_argument("file")
    ic.add_argument("--keep-old", action="store_true",
                    help="add to earlier CSV imports instead of replacing them")
    sub.add_parser("scan")
    sub.add_parser("review")
    a = sub.add_parser("add")
    a.add_argument("name")
    a.add_argument("--qty", type=int, default=1)
    r = sub.add_parser("remove")
    r.add_argument("name")
    c = sub.add_parser("collection")
    c.add_argument("--csv")
    idk = sub.add_parser("import-deck")
    idk.add_argument("file", help="text file with the decklist")
    idk.add_argument("--name", help="deck name (default: file name)")
    idk.add_argument("--commander", help="commander name, if the list doesn't mark it")
    cm = sub.add_parser("commanders")
    cm.add_argument("--top", type=int, default=10)
    b = sub.add_parser("build")
    b.add_argument("commander")
    b.add_argument("--hint", default="", help="what you want the deck to do")
    b.add_argument("--name", help="deck name (default: commander name)")
    b.add_argument("--no-ai", action="store_true", help="build with simple rules only")
    asm = sub.add_parser("assemble")
    asm.add_argument("deck_json")
    dis = sub.add_parser("disassemble")
    dis.add_argument("deck_name")
    sub.add_parser("decks")
    g = sub.add_parser("gauntlet")
    g.add_argument("--commanders", nargs="+", help="commander names (default: the built-in win-rate list)")
    g.add_argument("--count", type=int, help="how many decks (default: gauntlet_size in config.json)")
    s = sub.add_parser("simulate")
    s.add_argument("dck")
    s.add_argument("--target", type=int, default=100)
    s.add_argument("--games", type=int, help="run only about this many games, e.g. 50")
    t = sub.add_parser("tune")
    t.add_argument("deck_json")
    t.add_argument("--rounds", type=int, default=3)
    t.add_argument("--swaps", type=int, default=5)
    t.add_argument("--target", type=int, default=100, help="games vs each opponent per version")
    t.add_argument("--min-z", type=float, default=1.0,
                   help="how clearly a new version must win to be kept (1.0 ~ 84%% confident)")
    args = ap.parse_args()

    cfg = config.load()
    db = DB(config.path(cfg, "data_dir"))

    if args.cmd == "web":
        from mtg.web import serve
        serve()

    elif args.cmd == "setup-forge":
        folder = Path(args.folder.strip('"'))
        jars = sorted(folder.glob("forge-gui-desktop*jar-with-dependencies.jar"))
        if not jars:
            sys.exit(f"No forge-gui-desktop-...-jar-with-dependencies.jar in {folder}. Is that the Forge folder?")
        config.save_settings({"forge_cmd": f"java -Xmx3g -jar {jars[-1].name}",
                              "forge_cwd": folder.resolve().as_posix()})
        print(f"Forge set to {jars[-1].name} in {folder.resolve()}")

    elif args.cmd == "doctor":
        import shutil as sh
        def ok(flag, good, bad):
            print(("  OK   " if flag else "  FIX  ") + (good if flag else bad))
        print("Checking your setup:")
        for mod, pkg in [("cv2", "opencv-python"), ("numpy", "numpy"), ("PIL", "pillow"),
                         ("pytesseract", "pytesseract"), ("requests", "requests")]:
            try:
                __import__(mod)
                ok(True, f"Python package {pkg}", "")
            except ImportError:
                ok(False, "", f"Python package {pkg} missing: run  pip install -r requirements.txt")
        n = db.card_count()
        ok(n > 0, f"Card database: {n:,} printings", "Card database empty: run  python mtg.py update-cards")
        ok(len(db.collection_rows()) > 0, f"Collection: {len(db.collection_rows())} cards",
           "Collection empty: run  python mtg.py import-csv YOUR_EXPORT.csv  (or scan / add)")
        tess = cfg.get("tesseract_cmd", "")
        ok(Path(tess).exists() or bool(sh.which("tesseract")), "Tesseract OCR (photo scanning)",
           "Tesseract not found (only needed for photo scanning): see README")
        try:
            from mtg.ai import LocalAI
            LocalAI(cfg).check()
            ok(True, f"Ollama with model {cfg['ollama_model']}", "")
        except Exception as e:
            ok(False, "", f"AI: {e}")
        ok(bool(sh.which("java")), "Java", "Java not found: install Temurin 21 from adoptium.net (tick 'Add to PATH')")
        cwd = Path(cfg.get("forge_cwd") or ".")
        jar = cfg["forge_cmd"].split()[-1]
        ok((cwd / jar).exists() or Path(jar).exists(), f"Forge: {cwd / jar}",
           'Forge not set: run  python mtg.py setup-forge "C:/path/to/your/Forge folder"')
        gd = config.path(cfg, "gauntlet_dir")
        k = len(list(gd.glob("*.dck")))
        ok(k > 0, f"Gauntlet: {k} opponent decks", "No gauntlet decks: run  python mtg.py gauntlet")

    elif args.cmd == "update-cards":
        f = Path(args.file) if args.file else db.download_scryfall()
        print(f"Imported {db.import_scryfall(f):,} card printings.")

    elif args.cmd == "import-csv":
        if db.card_count() == 0:
            sys.exit("Card database is empty. Run:  python mtg.py update-cards")
        added, missing = db.import_csv(Path(args.file), replace=not args.keep_old)
        print(f"Imported {added} cards from {Path(args.file).name}.")
        if missing:
            print(f"{len(missing)} rows not matched (add them by hand with `python mtg.py add`):")
            for nm in missing[:30]:
                print("  -", nm)
        print(f"Collection now: {len(db.collection_rows())} cards, {len(db.owned())} unique.")

    elif args.cmd == "scan":
        from mtg.scanner import scan_folder
        inbox = config.path(cfg, "scan_inbox")
        st = scan_folder(db, cfg, inbox, config.path(cfg, "scan_done"), config.path(cfg, "review_dir"))
        print(f"\nAdded {st['added']}, need review {st['review']}, unreadable {st['failed']}.")
        if st["review"]:
            print("Run:  python mtg.py review")

    elif args.cmd == "review":
        from mtg.scanner import NameMatcher
        matcher = None
        items = db.pending()
        if not items:
            print("Nothing to review.")
        for item in items:
            guesses = json.loads(item["guesses"])
            print(f"\n{item['source']}  (OCR read: '{item['ocr_text']}')")
            open_image(item["crop_file"])
            for k, (nm, sc) in enumerate(guesses, 1):
                print(f"  {k}. {nm}  ({sc:.2f})")
            ans = input("Number, a card name, 's' to skip, 'x' to discard: ").strip()
            if ans.lower() == "s" or not ans:
                continue
            if ans.lower() == "x":
                db.resolve_pending(item["row_id"])
                continue
            if ans.isdigit() and 1 <= int(ans) <= len(guesses):
                name = guesses[int(ans) - 1][0]
            else:
                matcher = matcher or NameMatcher(db.names())
                found = matcher.best(ans, 1)
                name = found[0][0] if found and found[0][1] > 0.8 else None
                if not name:
                    print("  Couldn't find that card; skipped.")
                    continue
            printings = db.printings(name)
            db.add_to_collection(printings[-1], item["source"], len(printings) == 1)
            db.resolve_pending(item["row_id"])
            print(f"  Added {name}.")

    elif args.cmd == "add":
        card = db.card_by_name(args.name)
        if not card:
            from mtg.scanner import NameMatcher
            g = NameMatcher(db.names()).best(args.name, 3)
            sys.exit(f"Unknown card. Did you mean: {', '.join(n for n, _ in g)}?")
        for _ in range(args.qty):
            db.add_to_collection(card, "manual", False)
        print(f"Added {args.qty}x {card['name']}.")

    elif args.cmd == "remove":
        print("Removed." if db.remove_from_collection(args.name) else "Not in your collection.")

    elif args.cmd == "collection":
        rows = db.collection_rows()
        if args.csv:
            with open(args.csv, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["name", "set", "number", "price_usd", "printing_confident", "source", "added"])
                for r in rows:
                    w.writerow([r["name"], r["set_name"], r["collector_number"], r["price_usd"],
                                r["printing_confident"], r["source"], r["added_at"]])
            print(f"Wrote {len(rows)} cards to {args.csv}")
        else:
            free = {r["oracle_id"]: r["qty"] for r in db.owned(free_only=True)}
            allr = db.owned()
            for r in allr:
                f = free.get(r["oracle_id"], 0)
                tag = "" if f == r["qty"] else f"  ({r['qty'] - f} in decks)"
                print(f"{r['qty']:>3}x {r['name']:40} {r['set_name'] or ''}{tag}")
            print(f"\n{len(rows)} cards, {len(allr)} unique, {sum(free.values())} free (not in decks). "
                  f"Pending review: {len(db.pending())}")

    elif args.cmd == "import-deck":
        from mtg.decklist import convert
        if db.card_count() == 0:
            sys.exit("Card database is empty. Run:  python mtg.py update-cards")
        src = Path(args.file)
        text = src.read_text(encoding="utf-8-sig", errors="replace")
        path, notes = convert(db, text, args.name or src.stem, args.commander, config.ROOT / "decks")
        for n in notes:
            print("note:", n)
        print(f"Saved {path}\nSimulate it with:  python mtg.py simulate decks/{path.name}")

    elif args.cmd == "commanders":
        from mtg.builder import suggest_commanders
        sugg = suggest_commanders(db.owned(free_only=True), args.top)
        if not sugg:
            print("No legal commanders in your collection yet.")
        print(f"{'Commander':40} {'Colors':6} {'Cards':>5} {'Ramp':>4} {'Draw':>4} {'Remov':>5} {'Wipes':>5} Score")
        for d in sugg:
            print(f"{d['name'][:40]:40} {d['colors']:6} {d['playable_cards']:5} {d['ramp']:4} {d['draw']:4} "
                  f"{d['removal']:5} {d['wipes']:5} {d['score']:.2f}")

    elif args.cmd == "build":
        from mtg.builder import build_deck, save_deck
        deck = build_deck(db, cfg, args.commander, args.hint, use_ai=not args.no_ai)
        j, d = save_deck(deck, config.ROOT / "decks", args.name or deck["commander"])
        from mtg.builder import BASIC_NAMES
        n_land = sum(l["qty"] for l in deck["lands"])
        n_owned = sum(l["qty"] for l in deck["lands"] if l["name"] not in BASIC_NAMES)
        print(f"\nStrategy: {deck['strategy']}")
        print(f"Deck: 1 commander + {len(deck['spells'])} spells + {n_land} lands "
              f"({n_owned} non-basic from your collection, {n_land - n_owned} basics) = "
              f"{1 + len(deck['spells']) + n_land} cards")
        print(f"Saved {d} (Forge), {j} and a .md explanation.")

    elif args.cmd == "assemble":
        from mtg.builder import BASIC_NAMES
        deck = json.loads(Path(args.deck_json).read_text(encoding="utf-8"))
        name = deck.get("deck_name") or Path(args.deck_json).stem
        cards = [(deck["commander"], 1)] + [(s["name"], 1) for s in deck["spells"]]
        cards += [(l["name"], l["qty"]) for l in deck["lands"] if l["name"] not in BASIC_NAMES]
        problems = db.assemble(name, cards)
        print(f"'{name}' assembled: {sum(q for _, q in cards)} cards (plus basic lands) are now in use "
              f"and won't be offered for new decks.")
        if problems:
            print("Heads-up:\n  " + "\n  ".join(problems))

    elif args.cmd == "disassemble":
        n = db.disassemble(args.deck_name)
        print(f"Returned {n} cards from '{args.deck_name}' to the free pool." if n else
              f"No assembled deck called '{args.deck_name}'. See: python mtg.py decks")

    elif args.cmd == "decks":
        rows = db.assembled_decks()
        if not rows:
            print("No assembled decks yet.")
        for name, n in rows:
            print(f"  {name}  ({n} cards, excluding basics)")

    elif args.cmd == "gauntlet":
        from mtg.gauntlet import DEFAULT_COMMANDERS, build_gauntlet
        names = args.commanders or cfg.get("gauntlet_commanders") or DEFAULT_COMMANDERS
        count = args.count or (None if args.commanders else cfg.get("gauntlet_size", 50))
        print(f"Downloading {count or len(names)} average decks from EDHREC...")
        made = build_gauntlet(db, config.path(cfg, "gauntlet_dir"), names, count,
                             replace_old=not args.commanders)
        print(f"\n{len(made)} gauntlet decks saved in the gauntlet folder.")
        if count and len(made) < count:
            print(f"Only {len(made)} of {count} found. Add more with:  python mtg.py gauntlet --commanders \"Name\" ...")

    elif args.cmd == "simulate":
        from mtg.tuner import simulate
        from mtg.builder import slug
        sub_dir = f"quick{args.games}" if args.games else "full"
        res = simulate(Path(args.dck), config.ROOT / "runs" / slug(Path(args.dck).stem) / sub_dir, cfg,
                       args.target, args.games)
        print(f"\nWin rate {res['rate']:.1%} over {res['games']} games.")

    elif args.cmd == "tune":
        from mtg.tuner import tune
        tune(db, cfg, Path(args.deck_json), args.rounds, args.swaps, args.target, args.min_z)


if __name__ == "__main__":
    main()
