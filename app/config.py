import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from dotenv import load_dotenv


def service_url(value: str) -> str:
    if not value:
        return ""
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError("Service URLs require HTTP(S) and a host, with an optional base path")
    return value.rstrip("/")


def api_prefix(value: str) -> str:
    if value != "auto" and not re.fullmatch(r"/api/v[0-9]+", value):
        raise ValueError("SONARR_API_PREFIX must be auto or an observed /api/vN prefix")
    return value


@dataclass(frozen=True)
class PathMap:
    infini: str
    local: Path
    sonarr: str

    def __post_init__(self):
        for value in (self.infini, self.sonarr):
            path = PurePosixPath(value)
            if path.root != "/" or ".." in path.parts or str(path) != value or "\\" in value:
                raise ValueError("Remote path prefixes must be canonical absolute POSIX paths")
        if not self.local.is_absolute() or ".." in self.local.parts:
            raise ValueError("Local mapping prefixes must be absolute")


@dataclass(frozen=True)
class Settings:
    db: Path = Path("config/guardarr.db")
    sonarr_url: str = ""
    sonarr_key: str = field(default="", repr=False)
    sonarr_prefix: str = "auto"
    sonarr_instance: str = "sonarr"
    infini_url: str = ""
    infini_key: str = field(default="", repr=False)
    infini_auth: str = "header"
    infini_instance: str = "infinidysk"
    category: str = "guardarr"
    completed_root: Path = Path("/mnt/infinidysk/completed-symlinks")
    target_root: Path = Path("/mnt/infinidysk/.ids")
    library_root: Path = Path("/data/media/tv")
    path_maps: tuple[PathMap, ...] = ()
    extensions: tuple[str, ...] = (".mkv", ".mp4", ".avi", ".m4v", ".ts")
    poll_seconds: float = 15
    inventory_seconds: float = 300
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]")
    public_origin: str = ""
    fixture_mode: bool = False

    @property
    def secrets(self) -> tuple[str, ...]:
        return tuple(key for key in (self.sonarr_key, self.infini_key) if key)

    @classmethod
    def from_env(cls):
        load_dotenv()
        env = os.environ.get

        def key(name):
            file = env(name + "_FILE")
            return Path(file).read_text(encoding="utf-8").strip() if file else env(name, "")

        if env("GUARDARR_ENABLE_IMPORTS", "false").lower() not in {"false", "0"}:
            raise ValueError("Live import execution is unavailable in this build")
        if env("GUARDARR_CATEGORY", "guardarr") != "guardarr":
            raise ValueError("This build only accepts the dedicated guardarr category")
        infini_auth = env("INFINIDYSK_AUTH", "header")
        if infini_auth not in {"header", "query"}:
            raise ValueError("INFINIDYSK_AUTH must be header or query")
        maps = json.loads(env("GUARDARR_PATH_MAPS", "[]"))
        origin = service_url(env("GUARDARR_PUBLIC_ORIGIN", ""))
        if origin and urlsplit(origin).path:
            raise ValueError("GUARDARR_PUBLIC_ORIGIN must have no path")
        return cls(
            db=Path(env("GUARDARR_DB", str(cls.db))),
            sonarr_url=service_url(env("SONARR_URL", "")), sonarr_key=key("SONARR_API_KEY"),
            sonarr_prefix=api_prefix(env("SONARR_API_PREFIX", cls.sonarr_prefix)),
            sonarr_instance=env("GUARDARR_SONARR_INSTANCE", cls.sonarr_instance),
            infini_url=service_url(env("INFINIDYSK_URL", "")), infini_key=key("INFINIDYSK_API_KEY"),
            infini_auth=infini_auth,
            infini_instance=env("GUARDARR_INFINIDYSK_INSTANCE", cls.infini_instance),
            completed_root=Path(env("GUARDARR_COMPLETED_ROOT", str(cls.completed_root))),
            target_root=Path(env("GUARDARR_TARGET_ROOT", str(cls.target_root))),
            library_root=Path(env("GUARDARR_LIBRARY_ROOT", str(cls.library_root))),
            path_maps=tuple(PathMap(row["infini"], Path(row["local"]), row["sonarr"]) for row in maps),
            extensions=tuple(value.strip().lower() for value in
                             env("GUARDARR_VIDEO_EXTENSIONS", ",".join(cls.extensions)).split(",")),
            poll_seconds=max(1, float(env("GUARDARR_POLL_SECONDS", cls.poll_seconds))),
            inventory_seconds=max(15, float(env("GUARDARR_INVENTORY_SECONDS", cls.inventory_seconds))),
            allowed_hosts=tuple(host.strip() for host in
                                env("GUARDARR_ALLOWED_HOSTS", ",".join(cls.allowed_hosts)).split(",")),
            public_origin=origin,
            fixture_mode=env("GUARDARR_FIXTURES", "false").lower() in {"true", "1"},
        )
