"""Settings, loaded from config.json next to mtg.py (created with defaults on first run)."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "data_dir": "data",                 # card database, collection, image cache
    "scan_inbox": "scans/inbox",        # drop photos here
    "scan_done": "scans/done",          # processed photos are moved here
    "review_dir": "scans/review",       # crops that need you to confirm
    "tesseract_cmd": "C:/Program Files/Tesseract-OCR/tesseract.exe",
    "auto_accept_score": 0.86,          # name-match confidence needed to skip review
    "match_printing": True,             # compare against Scryfall images to find the exact printing
    "max_printings_to_compare": 40,

    "ollama_url": "http://localhost:11434",
    "ollama_model": "qwen2.5:7b",
    "ollama_context": 16384,
    "ollama_temperature": 0.4,

    "deck": {
        "lands": 36,
        "ramp": 10,
        "draw": 10,
        "removal": 8,
        "wipes": 2,
        "assume_basics": True,          # basic lands don't need to be in your collection
        "max_candidates_for_ai": 150,
        "ai_batch_size": 20
    },

    "forge_cmd": "java -Xmx3g -jar C:/Forge/forge-gui-desktop-jar-with-dependencies.jar",
    "forge_cwd": "C:/Forge",
    "gauntlet_dir": "gauntlet",
    "sim_workers": 2,
    "sim_mode": "duel",                 # "duel" = 1v1 vs each gauntlet deck, "pods" = 4-player
    "games_per_opponent": 2,            # duel mode
    "gauntlet_size": 50,
}


def load() -> dict:
    path = ROOT / "config.json"
    if not path.exists():
        path.write_text(json.dumps(DEFAULTS, indent=2), encoding="utf-8")
        return json.loads(json.dumps(DEFAULTS))
    user = json.loads(path.read_text(encoding="utf-8"))
    merged = json.loads(json.dumps(DEFAULTS))
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        else:
            merged[k] = v
    if merged["deck"].get("max_candidates_for_ai") == 220:  # old default was too big for small models
        merged["deck"]["max_candidates_for_ai"] = 150
    return merged


def path(cfg: dict, key: str) -> Path:
    p = Path(cfg[key])
    p = p if p.is_absolute() else ROOT / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def save_settings(changes: dict) -> None:
    """Update config.json, keeping everything else the user set."""
    path = ROOT / "config.json"
    current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else json.loads(json.dumps(DEFAULTS))
    current.update(changes)
    path.write_text(json.dumps(current, indent=2), encoding="utf-8")
