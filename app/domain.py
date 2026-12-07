from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Series:
    id: int
    tvdb_id: int
    title: str
    year: int | None
    kind: str
    aliases: tuple[str, ...] = ()
    path: str = ""
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class Episode:
    id: int
    series_id: int
    season: int
    number: int
    title: str
    absolute: int | None = None
    has_file: bool | None = None
    file_id: int | None = None
    aliases: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class Inventory:
    series: tuple[Series, ...]
    episodes: tuple[Episode, ...]


@dataclass(frozen=True)
class Download:
    id: str
    name: str
    category: str
    status: str
    storage: str = ""
    completed: int | None = None
    snapshot: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class SourceFile:
    relative: str
    sonarr_path: str
    identity: str = ""
    issue: str = ""
    ignored: bool = False


@dataclass(frozen=True)
class Rule:
    instance: str
    series_id: int
    tvdb_id: int
    season: int
    fingerprint: str
    offset: int = 0
    span: int = 1
    explicit: dict[str, list[int]] = field(default_factory=dict)
    id: int | None = None
    revision: int = 1
    enabled: bool = True

    def episode_numbers(self, source: int) -> tuple[int, ...]:
        if self.explicit:
            return tuple(self.explicit.get(str(source), []))
        first = (source - 1) * self.span + 1 + self.offset
        return tuple(range(first, first + self.span))
