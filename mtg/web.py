"""Local web app: `python mtg.py web` (or double-click start.bat).

Serves a page on http://127.0.0.1:8765 that only this computer can open.
Long tasks (build, simulate, tune, downloads) run as background jobs using the
same commands as the command line, so both ways of using the program match.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config
from .config import ROOT

PORT = 8765
STATIC = Path(__file__).resolve().parent / "web"
ALLOWED = {"build", "simulate", "tune", "gauntlet", "update-cards", "assemble", "disassemble", "scan",
           "setup-forge"}
JOBS: dict[str, dict] = {}
LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Background jobs
# ---------------------------------------------------------------------------

def start_job(argv: list[str], title: str) -> str:
    jid = uuid.uuid4().hex[:8]
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", **kw)
    job = {"id": jid, "title": title, "argv": argv, "proc": proc, "lines": [], "done": False,
           "rc": None, "started": time.time(), "stopped": False}

    def pump():
        for line in proc.stdout:
            with LOCK:
                job["lines"].append(line.rstrip("\n"))
        proc.wait()
        with LOCK:
            job["done"], job["rc"] = True, proc.returncode

    threading.Thread(target=pump, daemon=True).start()
    with LOCK:
        JOBS[jid] = job
    return jid


def stop_job(jid: str) -> None:
    job = JOBS.get(jid)
    if not job or job["done"]:
        return
    job["stopped"] = True
    pid = job["proc"].pid
    if os.name == "nt":  # kill the whole tree, including Forge's Java processes
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def mtg_cmd(*args: str) -> list[str]:
    return [sys.executable, "-u", str(ROOT / "mtg.py"), *args]


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def open_db():
    from .db import DB
    cfg = config.load()
    return cfg, DB(config.path(cfg, "data_dir"))


def read_dck(path: Path) -> dict:
    name, section, cmd, cards = path.stem, None, [], []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.lower().startswith("name="):
            name = line.split("=", 1)[1].strip()
        elif line.startswith("[") and line.endswith("]"):
            section = line[1:-1].lower()
        elif line and section in ("commander", "main"):
            first, _, rest = line.partition(" ")
            q, n = (int(first), rest) if first.isdigit() else (1, line)
            (cmd if section == "commander" else cards).append({"name": n.strip(), "qty": q})
    return {"name": name, "commander": [c["name"] for c in cmd], "cards": cards}


def sim_summary(run_dir: Path) -> dict | None:
    res, meta = run_dir / "results.jsonl", run_dir / "meta.json"
    if not (res.exists() and meta.exists()):
        return None
    import podsim  # noqa: E402  (lives next to mtg.py)
    m = json.loads(meta.read_text())
    me, duel = m["me"], m.get("mode") == "duel"
    games = []
    for line in res.read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            games += [{"seats": row["seats"], **g} for g in row["games"]]
    n = len(games)
    if not n:
        return None
    wins = sum(g["winner"] == me for g in games)
    lo, hi = podsim.wilson(wins, n)
    base = 0.5 if duel else 0.25
    per = []
    for opp in m["gauntlet"]:
        sub = [g for g in games if opp in g["seats"]]
        if sub:
            per.append({"name": opp.replace("Gauntlet - ", ""), "games": len(sub),
                        "wins": sum(g["winner"] == me for g in sub),
                        "losses": sum(g["winner"] == opp for g in sub)})
    per.sort(key=lambda r: (r["wins"] / r["games"], -r["games"]))
    turns = [g["turn"] for g in games if g["winner"] == me and g.get("turn")]
    return {"games": n, "wins": wins, "rate": wins / n, "lo": lo, "hi": hi, "baseline": base,
            "mode": "1v1" if duel else "4-player pods",
            "verdict": "above average" if lo > base else "below average" if hi < base else "not clear yet",
            "avg_win_turn": round(sum(turns) / len(turns), 1) if turns else None,
            "per_opponent": per, "planned": m.get("pods"), "when": res.stat().st_mtime}


def latest_sim(stem: str) -> dict | None:
    from .builder import slug
    base = ROOT / "runs" / slug(stem)
    if not base.exists():
        return None
    dirs = [d for d in base.iterdir() if (d / "results.jsonl").exists()]
    if not dirs:
        return None
    return sim_summary(max(dirs, key=lambda d: (d / "results.jsonl").stat().st_mtime))


def status() -> dict:
    import requests
    cfg, db = open_db()
    owned_rows = db.collection_rows()
    free = sum(r["qty"] for r in db.owned(free_only=True))
    gdir = config.path(cfg, "gauntlet_dir")
    cwd = Path(cfg.get("forge_cwd") or ".")
    jar = cfg["forge_cmd"].split()[-1]
    ai_ok, model_ok = False, False
    try:
        tags = requests.get(cfg["ollama_url"].rstrip("/") + "/api/tags", timeout=2).json()
        ai_ok = True
        names = [m.get("name", "") for m in tags.get("models", [])]
        model_ok = any(n == cfg["ollama_model"] or n.split(":")[0] == cfg["ollama_model"].split(":")[0]
                       for n in names)
    except Exception:
        pass
    decks_dir = ROOT / "decks"
    return {
        "cards_db": db.card_count(), "collection": len(owned_rows), "free": free,
        "unique": len(db.owned()), "pending_review": len(db.pending()),
        "gauntlet": len(list(gdir.glob("*.dck"))), "decks": len(list(decks_dir.glob("*.dck"))) if decks_dir.exists() else 0,
        "java": bool(shutil.which("java")), "forge": (cwd / jar).exists() or Path(jar).exists(),
        "forge_folder": cfg.get("forge_cwd", ""), "ollama": ai_ok, "model": model_ok,
        "model_name": cfg["ollama_model"], "tesseract": Path(cfg.get("tesseract_cmd", "")).exists()
        or bool(shutil.which("tesseract")),
        "settings": {k: cfg.get(k) for k in ("sim_mode", "games_per_opponent", "sim_workers", "gauntlet_size",
                                             "ollama_model")},
    }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, obj, code: int = 200, ctype: str = "application/json") -> None:
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    # ----------------------------------------------------------------- GET
    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                return self.send((STATIC / "index.html").read_bytes(), ctype="text/html; charset=utf-8")
            if u.path == "/api/status":
                return self.send(status())
            if u.path == "/api/collection":
                cfg, db = open_db()
                free = {r["oracle_id"]: r["qty"] for r in db.owned(free_only=True)}
                term = q.get("q", "").lower()
                rows = [{"name": r["name"], "qty": r["qty"], "free": free.get(r["oracle_id"], 0),
                         "type": (r["type_line"] or "").split("—")[0].strip(), "colors": r["color_identity"] or "",
                         "set": r["set_name"], "price": r["price_usd"]}
                        for r in db.owned() if not term or term in r["name"].lower()
                        or term in (r["type_line"] or "").lower()]
                return self.send({"total": len(rows), "rows": rows[:400]})
            if u.path == "/api/commanders":
                from .builder import suggest_commanders
                cfg, db = open_db()
                return self.send(suggest_commanders(db.owned(free_only=True), int(q.get("top", 60))))
            if u.path == "/api/decks":
                cfg, db = open_db()
                assembled = {n for n, _ in db.assembled_decks()}
                out = []
                d = ROOT / "decks"
                for f in sorted(d.glob("*.dck"), key=lambda p: p.stat().st_mtime, reverse=True) if d.exists() else []:
                    info = read_dck(f)
                    j = f.with_suffix(".json")
                    s = latest_sim(f.stem)
                    out.append({"file": f.name, "name": info["name"], "commander": info["commander"],
                                "built": j.exists(), "assembled": info["name"] in assembled,
                                "sim": {k: s[k] for k in ("games", "rate", "verdict", "mode")} if s else None})
                return self.send(out)
            if u.path == "/api/deck":
                f = ROOT / "decks" / Path(q["file"]).name
                info = read_dck(f)
                j = f.with_suffix(".json")
                info["built"] = json.loads(j.read_text(encoding="utf-8")) if j.exists() else None
                info["sim"] = latest_sim(f.stem)
                cfg, db = open_db()
                info["assembled"] = info["name"] in {n for n, _ in db.assembled_decks()}
                return self.send(info)
            if u.path.startswith("/api/job/"):
                jid = u.path.rsplit("/", 1)[1]
                job = JOBS.get(jid)
                if not job:
                    return self.send({"error": "no such job"}, 404)
                since = int(q.get("since", 0))
                with LOCK:
                    return self.send({"id": jid, "title": job["title"], "done": job["done"], "rc": job["rc"],
                                      "stopped": job["stopped"], "lines": job["lines"][since:],
                                      "total": len(job["lines"])})
            if u.path == "/api/jobs":
                with LOCK:
                    return self.send([{"id": j["id"], "title": j["title"], "done": j["done"]}
                                      for j in JOBS.values() if not j["done"]])
            self.send({"error": "not found"}, 404)
        except Exception as e:
            self.send({"error": str(e)}, 500)

    # ---------------------------------------------------------------- POST
    def do_POST(self):
        u = urlparse(self.path)
        try:
            data = self.body()
            if u.path == "/api/run":
                args = [str(a) for a in data.get("args", [])]
                if not args or args[0] not in ALLOWED:
                    return self.send({"error": "not allowed"}, 400)
                return self.send({"job": start_job(mtg_cmd(*args), data.get("title") or args[0])})
            if u.path == "/api/pull-model":
                cfg = config.load()
                if not shutil.which("ollama"):
                    return self.send({"error": "Ollama isn't installed. Get it from ollama.com/download, "
                                               "then come back to this page."}, 400)
                return self.send({"job": start_job(["ollama", "pull", cfg["ollama_model"]],
                                                   f"Downloading AI model {cfg['ollama_model']}")})
            if u.path.startswith("/api/stop/"):
                stop_job(u.path.rsplit("/", 1)[1])
                return self.send({"ok": True})
            if u.path == "/api/import-csv":
                cfg, db = open_db()
                if db.card_count() == 0:
                    return self.send({"error": "Download the card database first (Setup page)."}, 400)
                up = config.path(cfg, "data_dir") / "imports"
                up.mkdir(exist_ok=True)
                f = up / Path(data.get("filename") or "collection.csv").name
                f.write_text(data["text"], encoding="utf-8")
                added, missing = db.import_csv(f, replace=not data.get("keep_old"))
                return self.send({"added": added, "missing": missing, "unique": len(db.owned())})
            if u.path == "/api/import-deck":
                from .decklist import convert
                cfg, db = open_db()
                if db.card_count() == 0:
                    return self.send({"error": "Download the card database first (Setup page)."}, 400)
                name = (data.get("name") or "").strip() or "Imported deck"
                try:
                    path, notes = convert(db, data["text"], name, (data.get("commander") or "").strip() or None,
                                          ROOT / "decks")
                except SystemExit as e:
                    return self.send({"error": str(e)}, 400)
                return self.send({"file": path.name, "notes": notes})
            if u.path == "/api/add-card":
                cfg, db = open_db()
                card = db.card_by_name(data["name"].strip())
                if not card:
                    from .scanner import NameMatcher
                    g = NameMatcher(db.names()).best(data["name"], 3)
                    return self.send({"error": "Unknown card.", "suggestions": [n for n, _ in g]}, 400)
                for _ in range(max(1, int(data.get("qty", 1)))):
                    db.add_to_collection(card, "manual", False)
                return self.send({"added": card["name"]})
            if u.path == "/api/settings":
                keys = {"sim_mode", "games_per_opponent", "sim_workers", "gauntlet_size", "ollama_model"}
                changes = {k: v for k, v in data.items() if k in keys}
                for k in ("games_per_opponent", "sim_workers", "gauntlet_size"):
                    if k in changes:
                        changes[k] = max(1, int(changes[k]))
                config.save_settings(changes)
                return self.send({"ok": True})
            if u.path == "/api/pick-folder":
                return self.send({"folder": pick_folder(data.get("title", "Choose a folder"))})
            self.send({"error": "not found"}, 404)
        except Exception as e:
            self.send({"error": str(e)}, 500)


def pick_folder(title: str) -> str:
    """Native folder picker on this PC (the browser can't see full paths)."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        folder = filedialog.askdirectory(title=title)
        root.destroy()
        return folder or ""
    except Exception:
        return ""


def serve(open_browser: bool = True) -> None:
    sys.path.insert(0, str(ROOT))
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Commander Lab is running at {url}\nKeep this window open while you use it. Close it to quit.")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for jid in list(JOBS):
            stop_job(jid)
