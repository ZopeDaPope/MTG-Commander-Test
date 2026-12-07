"""Photo of one card -> straightened card image -> name via OCR -> card database match.

Steps for each photo:
  1. Find the card's outline and warp it to a flat, upright rectangle.
  2. OCR the name bar (tries normal + inverted text and both orientations).
  3. Fuzzy-match the text against every card name in the database.
  4. Optionally compare the photo with each printing's Scryfall image to pick
     the exact set (Revised vs a reprint, etc.).
  5. Confident matches go into the collection; the rest go to a review list.
"""
from __future__ import annotations

import difflib
import re
import shutil
import time
from pathlib import Path

import cv2
import numpy as np
import pytesseract
import requests

from .db import DB, HEADERS

CARD_W, CARD_H = 630, 880            # 2.5 x 3.5 inch ratio
NAME_BOX = (0.055, 0.040, 0.78, 0.105)  # x0, y0, x1, y1 as fractions of the card
PHOTO_TYPES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic"}
BASICS = {"Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes"}


# ---------------------------------------------------------------------------
# 1. Find and straighten the card
# ---------------------------------------------------------------------------

def _order_corners(pts: np.ndarray) -> np.ndarray:
    pts = pts.reshape(4, 2).astype("float32")
    s, d = pts.sum(1), np.diff(pts, axis=1).ravel()
    return np.array([pts[s.argmin()], pts[d.argmin()], pts[s.argmax()], pts[d.argmax()]], dtype="float32")


def find_card(img: np.ndarray) -> tuple[np.ndarray, bool]:
    """Return (upright card image, found_outline)."""
    h, w = img.shape[:2]
    scale = 1000 / max(h, w)
    small = cv2.resize(img, None, fx=scale, fy=scale) if scale < 1 else img.copy()
    s = scale if scale < 1 else 1.0
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    best = None
    for edges in (cv2.Canny(gray, 30, 120), cv2.Canny(gray, 60, 200)):
        edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=2)
        contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for c in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
            area = cv2.contourArea(c)
            if area < 0.15 * gray.shape[0] * gray.shape[1]:
                break
            approx = cv2.approxPolyDP(c, 0.02 * cv2.arcLength(c, True), True)
            if len(approx) == 4:
                best = approx
                break
            rect = cv2.boxPoints(cv2.minAreaRect(c))  # rounded corners: fall back to min box
            best = rect.reshape(4, 1, 2).astype(np.int32)
            break
        if best is not None:
            break
    if best is None:
        card = img  # assume the photo is already cropped to the card
        if card.shape[1] > card.shape[0]:
            card = cv2.rotate(card, cv2.ROTATE_90_CLOCKWISE)
        return cv2.resize(card, (CARD_W, CARD_H)), False

    corners = _order_corners(best.astype("float32") / s)
    tl, tr, br, bl = corners
    width = (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl)) / 2
    height = (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr)) / 2
    if width > height:  # card lies sideways: rotate corner order so the long edge is vertical
        corners = np.array([bl, tl, tr, br], dtype="float32")
    dst = np.array([[0, 0], [CARD_W - 1, 0], [CARD_W - 1, CARD_H - 1], [0, CARD_H - 1]], dtype="float32")
    m = cv2.getPerspectiveTransform(corners, dst)
    return cv2.warpPerspective(img, m, (CARD_W, CARD_H)), True


# ---------------------------------------------------------------------------
# 2. Read the name
# ---------------------------------------------------------------------------

def _ocr_variants(card: np.ndarray) -> list[str]:
    x0, y0, x1, y1 = NAME_BOX
    roi = card[int(y0 * CARD_H):int(y1 * CARD_H), int(x0 * CARD_W):int(x1 * CARD_W)]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    texts = []
    for variant in (otsu, 255 - otsu, gray):
        txt = pytesseract.image_to_string(variant, config="--psm 7")
        txt = re.sub(r"[^A-Za-z0-9',\- ]", " ", txt)
        txt = re.sub(r"\s+", " ", txt).strip()
        if len(txt) >= 3:
            texts.append(txt)
    return texts


class NameMatcher:
    def __init__(self, names: list[str]):
        self.names = names
        self.lower = {n.lower(): n for n in names}
        self.by_initial: dict[str, list[str]] = {}
        for n in self.lower:
            self.by_initial.setdefault(n[:1], []).append(n)

    def best(self, text: str, k: int = 3) -> list[tuple[str, float]]:
        t = text.lower().strip()
        if t in self.lower:
            return [(self.lower[t], 1.0)]
        out = {}
        # OCR often adds junk after the name (mana symbols); try prefixes too.
        words = t.split()
        tries = {t} | {" ".join(words[:i]) for i in range(1, len(words))}
        for cand in tries:
            if len(cand) < 3:
                continue
            pool = self.by_initial.get(cand[:1], []) + self.by_initial.get("", [])
            for m in difflib.get_close_matches(cand, pool or list(self.lower), n=k, cutoff=0.55):
                score = difflib.SequenceMatcher(None, cand, m).ratio()
                # penalise prefix-only matches a little
                score *= 0.97 if cand != t else 1.0
                out[m] = max(out.get(m, 0), score)
        if not out:  # first letter may be misread; search everything
            for m in difflib.get_close_matches(t, list(self.lower), n=k, cutoff=0.55):
                out[m] = difflib.SequenceMatcher(None, t, m).ratio() * 0.95
        ranked = sorted(out.items(), key=lambda kv: kv[1], reverse=True)[:k]
        return [(self.lower[n], s) for n, s in ranked]


# ---------------------------------------------------------------------------
# 3. Pick the printing by image similarity
# ---------------------------------------------------------------------------

def dhash(img: np.ndarray, size: int = 16) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    small = cv2.resize(gray, (size + 1, size), interpolation=cv2.INTER_AREA)
    return (small[:, 1:] > small[:, :-1]).ravel()


def _art(card: np.ndarray) -> np.ndarray:
    h, w = card.shape[:2]
    return card[int(0.11 * h):int(0.55 * h), int(0.08 * w):int(0.92 * w)]


def pick_printing(card_img: np.ndarray, printings: list, cache: Path, limit: int):
    """Return (best printing row, confident?)."""
    if len(printings) == 1:
        return printings[0], True
    target = dhash(_art(card_img))
    scored = []
    for p in printings[-limit:]:
        if not p["image_url"]:
            continue
        f = cache / f"{p['id']}.jpg"
        if not f.exists():
            try:
                r = requests.get(p["image_url"], headers=HEADERS, timeout=20)
                r.raise_for_status()
                f.write_bytes(r.content)
                time.sleep(0.08)  # be polite to Scryfall
            except requests.RequestException:
                continue
        ref = cv2.imread(str(f))
        if ref is None:
            continue
        ref = cv2.resize(ref, (CARD_W, CARD_H))
        scored.append((int(np.count_nonzero(dhash(_art(ref)) != target)), p))
    if not scored:
        return printings[-1], False
    scored.sort(key=lambda t: t[0])
    best_d = scored[0][0]
    runner = scored[1][0] if len(scored) > 1 else 256
    confident = best_d < 70 and runner - best_d >= 12
    return scored[0][1], confident


# ---------------------------------------------------------------------------
# 4. Process photos
# ---------------------------------------------------------------------------

def identify(card_img: np.ndarray, matcher: NameMatcher) -> tuple[list[tuple[str, float]], str]:
    """Try both orientations; return (ranked guesses, raw OCR text)."""
    best, raw = [], ""
    for img in (card_img, cv2.rotate(card_img, cv2.ROTATE_180)):
        for text in _ocr_variants(img):
            guesses = matcher.best(text)
            if guesses and (not best or guesses[0][1] > best[0][1]):
                best, raw = guesses, text
        if best and best[0][1] >= 0.97:
            break
    return best, raw


def scan_folder(db: DB, cfg: dict, inbox: Path, done: Path, review: Path) -> dict:
    if cfg.get("tesseract_cmd") and Path(cfg["tesseract_cmd"]).exists():
        pytesseract.pytesseract.tesseract_cmd = cfg["tesseract_cmd"]
    if db.card_count() == 0:
        raise SystemExit("Card database is empty. Run:  python mtg.py update-cards")
    matcher = NameMatcher(db.names())
    cache = db.data_dir / "image_cache"
    cache.mkdir(exist_ok=True)
    stats = {"added": 0, "review": 0, "failed": 0}
    photos = sorted(p for p in inbox.iterdir() if p.suffix.lower() in PHOTO_TYPES)
    for i, photo in enumerate(photos, 1):
        img = cv2.imread(str(photo))
        if img is None:
            print(f"[{i}/{len(photos)}] {photo.name}: can't open (HEIC? convert to JPG)")
            stats["failed"] += 1
            continue
        card_img, found = find_card(img)
        guesses, raw = identify(card_img, matcher)
        top = guesses[0] if guesses else None
        if top and top[1] >= cfg["auto_accept_score"]:
            printings = db.printings(top[0])
            if not printings:
                top = None
        if top and top[1] >= cfg["auto_accept_score"]:
            if cfg["match_printing"] and top[0] not in BASICS:
                card, sure = pick_printing(card_img, printings, cache, cfg["max_printings_to_compare"])
            else:
                card, sure = printings[-1], len(printings) == 1
            db.add_to_collection(card, photo.name, sure)
            stats["added"] += 1
            print(f"[{i}/{len(photos)}] {photo.name}: {card['name']} ({card['set_name']}"
                  f"{'' if sure else ', printing uncertain'}) score {top[1]:.2f}")
        else:
            crop = review / f"{photo.stem}_card.jpg"
            cv2.imwrite(str(crop), card_img)
            db.add_pending(str(crop), photo.name, raw, guesses)
            stats["review"] += 1
            g = ", ".join(f"{n} ({s:.2f})" for n, s in guesses) or "nothing readable"
            print(f"[{i}/{len(photos)}] {photo.name}: needs review - read '{raw}' -> {g}"
                  f"{'' if found else ' [card outline not found]'}")
        shutil.move(str(photo), str(done / photo.name))
    return stats
