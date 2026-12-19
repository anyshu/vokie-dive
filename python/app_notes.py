"""Per-app user notes persisted locally and injected only for the matching active app."""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

MAX_APPS = 20
MAX_NOTES_PER_APP = 5
MAX_NOTE_CHARS = 240

_DEFAULT_NOTES_PATH = Path(__file__).resolve().parent.parent / ".app_notes.json"
_NORM_RE = re.compile(r"[\s\-_.:/\\()（）\[\]【】]+")


def _normalize_app_token(name: str) -> str:
    return _NORM_RE.sub("", (name or "").strip().lower())


def _canonical_key(name: str) -> str:
    raw = (name or "").strip()
    if not raw:
        return ""
    try:
        from turbo_engine import canonical_app_key

        ck = canonical_app_key(raw)
        if ck:
            return _normalize_app_token(ck)
    except Exception:
        pass
    return _normalize_app_token(raw)


class AppNotesStore:
    """Thread-safe JSON store for per-app instructions (never overrides safety gates)."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        env_path = os.environ.get("SKYDIVE_APP_NOTES_PATH", "").strip()
        if env_path:
            return Path(os.path.expanduser(env_path))
        return _DEFAULT_NOTES_PATH

    def _load_unlocked(self) -> dict[str, list[str]]:
        p = self.path
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        cleaned: dict[str, list[str]] = {}
        for app_name, items in data.items():
            key = str(app_name).strip()
            if not key or not isinstance(items, list):
                continue
            notes = [
                str(n).strip()[:MAX_NOTE_CHARS]
                for n in items
                if str(n).strip()
            ][:MAX_NOTES_PER_APP]
            if notes:
                cleaned[key] = notes
            if len(cleaned) >= MAX_APPS:
                break
        return cleaned

    def _save_unlocked(self, data: dict[str, list[str]]) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)

    def _find_matching_key(self, data: dict[str, list[str]], app_name: str) -> str | None:
        raw = (app_name or "").strip()
        if not raw:
            return None
        lower = raw.lower()
        for existing in data:
            if existing.lower() == lower:
                return existing
        norm = _normalize_app_token(raw)
        canon = _canonical_key(raw)
        for existing in data:
            if norm and _normalize_app_token(existing) == norm:
                return existing
            if canon and _canonical_key(existing) == canon:
                return existing
        return None

    def list_notes(self) -> dict[str, list[str]]:
        with self._lock:
            return {k: list(v) for k, v in self._load_unlocked().items()}

    def get_notes_for_app(self, app_name: str) -> list[str]:
        with self._lock:
            data = self._load_unlocked()
            key = self._find_matching_key(data, app_name)
            return list(data[key]) if key is not None else []

    def add_note(self, app_name: str, note: str) -> list[str]:
        clean_app = (app_name or "").strip()
        clean_note = (note or "").strip()[:MAX_NOTE_CHARS]
        if not clean_app:
            raise ValueError("app name cannot be empty")
        if not clean_note:
            raise ValueError("note cannot be empty")
        with self._lock:
            data = self._load_unlocked()
            key = self._find_matching_key(data, clean_app)
            if key is None:
                if len(data) >= MAX_APPS:
                    raise ValueError(f"maximum number of apps ({MAX_APPS}) reached")
                key = clean_app
                data[key] = []
            notes = data[key]
            if clean_note not in notes:
                if len(notes) >= MAX_NOTES_PER_APP:
                    raise ValueError(f"maximum notes per app ({MAX_NOTES_PER_APP}) reached for {key}")
                notes.append(clean_note)
                self._save_unlocked(data)
            return list(notes)

    def remove_notes(self, app_name: str, index: int | None = None) -> dict[str, list[str]]:
        with self._lock:
            data = self._load_unlocked()
            key = self._find_matching_key(data, app_name)
            if key is None:
                return {k: list(v) for k, v in data.items()}
            if index is None:
                del data[key]
            else:
                notes = data[key]
                if 0 <= index < len(notes):
                    del notes[index]
                if not notes:
                    del data[key]
            self._save_unlocked(data)
            return {k: list(v) for k, v in data.items()}

    def clear(self) -> None:
        with self._lock:
            self._save_unlocked({})


app_notes_store = AppNotesStore()
