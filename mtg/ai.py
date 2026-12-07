"""Tiny client for a local Ollama model, with JSON answers and retries."""
from __future__ import annotations

import json
import re

import requests


class AIError(RuntimeError):
    pass


class LocalAI:
    def __init__(self, cfg: dict):
        self.url = cfg["ollama_url"].rstrip("/") + "/api/chat"
        self.model = cfg["ollama_model"]
        self.options = {"num_ctx": cfg["ollama_context"], "temperature": cfg["ollama_temperature"]}

    def check(self) -> None:
        base = self.url.rsplit("/api/", 1)[0]
        try:
            tags = requests.get(base + "/api/tags", timeout=5).json()
        except requests.RequestException:
            raise AIError(f"Can't reach Ollama at {base}. Is the Ollama app running?")
        names = [m.get("name", "") for m in tags.get("models", [])]
        if not any(n == self.model or n.split(":")[0] == self.model.split(":")[0] for n in names):
            raise AIError(f"Model '{self.model}' isn't downloaded. Run:  ollama pull {self.model}")

    def ask_json(self, system: str, user: str, validate=None, tries: int = 3,
                 accept_partial: bool = False) -> dict:
        """Ask for a JSON object. `validate(obj)` returns a list of problems;
        problems are sent back to the model so it can fix its answer."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        last_err = "no answer"
        best = None
        for _ in range(tries):
            try:
                r = requests.post(self.url, json={"model": self.model, "messages": messages, "format": "json",
                                                  "stream": False, "options": self.options}, timeout=900)
                r.raise_for_status()
                content = r.json()["message"]["content"]
            except (requests.RequestException, KeyError, ValueError) as e:
                raise AIError(f"Ollama request failed: {e}")
            obj = _parse_json(content)
            if obj is None:
                last_err = "That was not valid JSON."
            else:
                problems = validate(obj) if validate else []
                if not problems:
                    return obj
                best = obj
                last_err = "Fix these problems and answer again with the full JSON:\n- " + "\n- ".join(problems[:25])
            messages += [{"role": "assistant", "content": content}, {"role": "user", "content": last_err}]
        if accept_partial and best is not None:
            return best  # caller keeps the valid parts
        raise AIError(f"Model couldn't produce a usable answer: {last_err[:300]}")


def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                return None
    return None
