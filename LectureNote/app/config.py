from __future__ import annotations
import os
from pathlib import Path
from dataclasses import dataclass
import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / '.env')

@dataclass
class Settings:
    raw: dict
    path: Path

    def source_dir(self, name: str) -> Path:
        return Path(self.raw[name]).expanduser()

    @property
    def output_dir(self) -> Path:
        v = Path(self.raw.get('output_dir', './outputs')).expanduser()
        return v if v.is_absolute() else ROOT / v

    @property
    def db_path(self) -> Path:
        return self.output_dir / 'lectures.db'

    @property
    def subjects(self) -> list[dict]:
        return self.raw['subjects']

    @property
    def has_api_key(self) -> bool:
        return bool(os.environ.get('OPENAI_API_KEY', '').strip())

    @property
    def notes_backend(self) -> str:
        from .codex_backend import backend_name
        return backend_name()

    @property
    def has_notes_backend(self) -> bool:
        return self.notes_backend != 'unavailable'


def load_settings(path: Path | None = None) -> Settings:
    path = path or ROOT / 'config' / 'timetable.yaml'
    with open(path, encoding='utf-8') as f:
        raw = yaml.safe_load(f)
    settings = Settings(raw, path)
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    return settings
