"""Каталог персонажей и локаций, нормализация имён и алиасов."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_NON_WORD = re.compile(r"[^a-zа-я0-9]+", re.IGNORECASE)
_SPACES = re.compile(r"\s+")
_PARENS = re.compile(r"\([^)]*\)")


def normalize_name(value: str | None) -> str:
    if not value:
        return ""
    text = str(value).strip().lower().replace("ё", "е").replace("й", "и")
    # Латинские двойники в кириллических именах (редко, но встречаются в РП).
    table = str.maketrans(
        {
            "a": "а",
            "b": "в",
            "c": "с",
            "e": "е",
            "h": "н",
            "k": "к",
            "m": "м",
            "o": "о",
            "p": "р",
            "t": "т",
            "x": "х",
            "y": "у",
        }
    )
    text = text.translate(table)
    text = _NON_WORD.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


@dataclass(frozen=True)
class Character:
    id: str
    name: str
    role: str
    squad: str
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class Location:
    id: str
    name: str
    number: str
    kind: str
    description: str
    aliases: tuple[str, ...]
    raw: dict[str, Any] = field(repr=False, compare=False)


class Catalog:
    def __init__(self, data_dir: Path):
        chars_raw = json.loads((data_dir / "characters.json").read_text(encoding="utf-8"))
        locs_raw = json.loads((data_dir / "locations.json").read_text(encoding="utf-8"))

        self.squads: dict[str, dict[str, Any]] = chars_raw.get("squads", {})
        self.characters: list[Character] = []
        for item in chars_raw.get("characters", []):
            aliases = tuple(dict.fromkeys([item["name"], *item.get("aliases", [])]))
            self.characters.append(
                Character(
                    id=item["id"],
                    name=item["name"],
                    role=item.get("role", ""),
                    squad=item.get("squad", "staff"),
                    aliases=aliases,
                )
            )
        self.characters_by_id = {c.id: c for c in self.characters}
        self.squad_names = {
            "red": "Цыркачи",
            "orange": "Театр",
            "yellow": "Художники",
            "green": "Спорт",
            "cyan": "Фото кружок",
            "blue": "Писатели",
            "purple": "Научное направление",
            "staff": "Другие",
        }

        self.map_meta: dict[str, Any] = locs_raw.get("map", {})
        self.locations: list[Location] = []
        for item in locs_raw.get("locations", []):
            aliases = tuple(dict.fromkeys([item["name"], *item.get("aliases", []), item["id"]]))
            self.locations.append(
                Location(
                    id=item["id"],
                    name=item["name"],
                    number=str(item.get("number", "")),
                    kind=item.get("kind", "canon"),
                    description=item.get("description", ""),
                    aliases=aliases,
                    raw=item,
                )
            )
        self.locations_by_id = {loc.id: loc for loc in self.locations}
        # Некоторые описания карты используют «корпус» как общий домик отряда.
        # Добавим алиас к cabins, не меняя публичный JSON локаций.
        self._char_index: dict[str, set[str]] = {}
        for c in self.characters:
            for alias in (*c.aliases, c.id):
                key = normalize_name(alias)
                if key:
                    self._char_index.setdefault(key, set()).add(c.id)

        self._loc_index: dict[str, set[str]] = {}
        for loc in self.locations:
            for alias in loc.aliases:
                key = normalize_name(alias)
                if key:
                    self._loc_index.setdefault(key, set()).add(loc.id)

    # --- Персонажи ---------------------------------------------------------

    def _match_alias(self, raw: str, index: dict[str, set[str]]) -> str | None:
        key = normalize_name(raw)
        if not key:
            return None
        direct = index.get(key)
        if direct:
            return next(iter(direct)) if len(direct) == 1 else None

        without_parens = normalize_name(_PARENS.sub(" ", str(raw)))
        if without_parens and without_parens != key:
            direct = index.get(without_parens)
            if direct:
                return next(iter(direct)) if len(direct) == 1 else None
            key = without_parens

        # Модель может вернуть «Кейт Руссу (Кейт)», «персонаж Кейт» и т.п.
        candidates: list[tuple[int, str]] = []
        for alias, ids in index.items():
            if len(ids) != 1:
                continue
            if re.search(rf"(?:^| ){re.escape(alias)}(?:$| )", key):
                candidates.append((len(alias), next(iter(ids))))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        best_len, best_id = candidates[0]
        if len(candidates) > 1 and candidates[1][0] == best_len and candidates[1][1] != best_id:
            return None
        return best_id

    def resolve_character(self, raw: str | None) -> str | None:
        return self._match_alias(str(raw or ""), self._char_index)

    # --- Локации -----------------------------------------------------------

    def resolve_location(self, raw: Any) -> str | None:
        if raw is None:
            return None
        text = str(raw).strip()
        raw_lower = text.lower().strip()
        if not text or raw_lower in {"null", "none", "unknown", "n/a", "-", "—"}:
            return None
        if normalize_name(text) in {
            "неизвестно",
            "нет",
            "в пути",
            "вне лагеря",
            "без локации",
            "не указано",
        }:
            return None
        return self._match_alias(text, self._loc_index)

    def character_name(self, character_id: str) -> str:
        c = self.characters_by_id.get(character_id)
        return c.name if c else character_id

    def location_name(self, location_id: str | None) -> str | None:
        if not location_id:
            return None
        loc = self.locations_by_id.get(location_id)
        return loc.name if loc else None
