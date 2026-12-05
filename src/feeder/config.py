"""Configuration loading, validation, masking, and persistence.

The public configuration is deliberately small and explicit. Environment
variables override file values so container deployments never need to bake
secrets into an image.
"""

from __future__ import annotations

import copy
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_CONFIG_PATH = Path(os.environ.get("FEEDER_CONFIG", "/data/config.toml"))
MASK = "********"


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    base_url: str = "http://localhost:8000"


class DatabaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = "/data/feeder.db"


class BandcampConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity_token: str = ""
    user_agent: str = "BandcampFeeder/0.1 (+https://github.com/AdrianBegg/bandcamp-feeder)"
    proxy_audio: bool = False
    streaming_url_ttl_seconds: int = Field(default=3600, ge=0)


class SubsonicConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = "feeder"
    password: str = "change-me"


class SyncConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheduler_enabled: bool = True
    run_on_startup: bool = False
    fan_feed_interval: int = Field(default=3600, ge=60)
    library_interval: int = Field(default=86400, ge=60)
    preorder_interval: int = Field(default=21600, ge=60)
    songkick_interval: int = Field(default=86400, ge=60)
    songkick_jitter: float = Field(default=0.1, ge=0, le=1)


class MixtapeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_size: int = Field(default=25, ge=1, le=500)
    cooldown_days: int = Field(default=90, ge=1)
    recent_albums: int = Field(default=20, ge=1, le=100)
    min_shared_albums: int = Field(default=2, ge=1)
    fan_overlap_boost: float = Field(default=0.25, ge=0)
    catalog_candidate_limit: int = Field(default=200, ge=1)


class RateLimitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bandcamp_rps: float = Field(default=2.0, gt=0)
    bandcamp_burst: int = Field(default=3, ge=1)
    songkick_rps: float = Field(default=2.0, gt=0)
    songkick_burst: int = Field(default=3, ge=1)
    backoff_base: float = Field(default=5.0, gt=0)
    backoff_factor: float = Field(default=2.0, ge=1)
    backoff_max: float = Field(default=300.0, gt=0)
    max_retries: int = Field(default=5, ge=0, le=20)


class TargetLocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tier: Literal["local_city", "national"]
    city: str | None = None
    country: str | None = None

    @model_validator(mode="after")
    def _required_field(self) -> "TargetLocation":
        if self.tier == "local_city" and not (self.city or "").strip():
            raise ValueError("local_city target requires a city")
        if self.tier == "national" and not (self.country or "").strip():
            raise ValueError("national target requires a country")
        return self


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server: ServerConfig = Field(default_factory=ServerConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    bandcamp: BandcampConfig = Field(default_factory=BandcampConfig)
    subsonic: SubsonicConfig = Field(default_factory=SubsonicConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    mixtape: MixtapeConfig = Field(default_factory=MixtapeConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    target_locations: list[TargetLocation] = Field(default_factory=list)
    tag_weights: dict[str, float] = Field(default_factory=dict)
    fake_upstream: bool = False

    @field_validator("tag_weights")
    @classmethod
    def _validate_weights(cls, value: dict[str, float]) -> dict[str, float]:
        for tag, weight in value.items():
            if not tag.strip():
                raise ValueError("tag names may not be empty")
            if weight < 0:
                raise ValueError(f"tag weight for {tag!r} may not be negative")
        return value

    @model_validator(mode="after")
    def _validate_locations(self) -> "Config":
        seen: set[tuple[str, str]] = set()
        for loc in self.target_locations:
            key = (loc.tier, (loc.city if loc.tier == "local_city" else loc.country) or "")
            key = (key[0], key[1].strip().casefold())
            if key in seen:
                raise ValueError("duplicate target location")
            seen.add(key)
        return self


SECRET_PATHS: tuple[tuple[str, ...], ...] = (
    ("bandcamp", "identity_token"),
    ("subsonic", "password"),
)


def _deep_merge(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _mask_paths(data: dict[str, Any]) -> dict[str, Any]:
    masked = copy.deepcopy(data)
    for path in SECRET_PATHS:
        node: Any = masked
        for part in path[:-1]:
            if not isinstance(node, dict) or part not in node:
                node = None
                break
            node = node[part]
        if isinstance(node, dict) and path[-1] in node:
            node[path[-1]] = MASK
    return masked


def _restore_masked(update: dict[str, Any], current: Config) -> dict[str, Any]:
    restored = copy.deepcopy(update)
    for path in SECRET_PATHS:
        node: Any = restored
        for part in path[:-1]:
            if not isinstance(node, dict) or part not in node:
                node = None
                break
            node = node[part]
        if not isinstance(node, dict):
            continue
        key = path[-1]
        if node.get(key) == MASK:
            existing: Any = current
            for part in path:
                existing = getattr(existing, part)
            node[key] = existing
    return restored


def _apply_env(config: Config) -> Config:
    data = config.model_dump()
    if token := os.environ.get("BANDCAMP_IDENTITY_TOKEN"):
        data["bandcamp"]["identity_token"] = token
    if password := os.environ.get("SUBSONIC_PASSWORD"):
        data["subsonic"]["password"] = password
    if username := os.environ.get("SUBSONIC_USERNAME"):
        data["subsonic"]["username"] = username
    if db_path := os.environ.get("FEEDER_DATABASE_PATH"):
        data["database"]["path"] = db_path
    if fake := os.environ.get("FEEDER_FAKE_UPSTREAM"):
        data["fake_upstream"] = fake.strip().lower() in {"1", "true", "yes", "on"}
    return Config.model_validate(data)


def load_config(path: str | Path | None = None) -> Config:
    """Load config from TOML, then apply environment overrides."""
    config_path = Path(path) if path is not None else Path(
        os.environ.get("FEEDER_CONFIG", DEFAULT_CONFIG_PATH)
    )
    raw: dict[str, Any] = {}
    if config_path.exists():
        with config_path.open("rb") as handle:
            raw = tomllib.load(handle)
    config = Config.model_validate(raw)
    return _apply_env(config)


def masked_dict(config: Config) -> dict[str, Any]:
    return _mask_paths(config.model_dump(mode="json"))


def update_config(
    current: Config,
    update: dict[str, Any],
    *,
    path: str | Path | None = None,
    persist: bool = True,
) -> Config:
    """Merge a partial update, restore masked secrets, validate, and persist."""
    restored = _restore_masked(update, current)
    merged = _deep_merge(current.model_dump(), restored)
    new_config = Config.model_validate(merged)
    if persist:
        save_config(new_config, path)
    return new_config


def save_config(config: Config, path: str | Path | None = None) -> None:
    config_path = Path(path) if path is not None else Path(
        os.environ.get("FEEDER_CONFIG", DEFAULT_CONFIG_PATH)
    )
    config_path.parent.mkdir(parents=True, exist_ok=True)
    text = dump_toml(config.model_dump(mode="json"))
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{config_path.name}.", dir=str(config_path.parent), text=True
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, config_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise TypeError(f"cannot encode {type(value).__name__} as TOML")


def dump_toml(data: dict[str, Any]) -> str:
    """Small deterministic TOML writer for the config schema."""
    lines: list[str] = []

    def write_table(prefix: str, table: dict[str, Any]) -> None:
        scalars = {
            key: value
            for key, value in table.items()
            if not isinstance(value, dict)
            and not (isinstance(value, list) and value and isinstance(value[0], dict))
        }
        subtables = {
            key: value for key, value in table.items() if isinstance(value, dict)
        }
        arrays = {
            key: value
            for key, value in table.items()
            if isinstance(value, list) and value and isinstance(value[0], dict)
        }
        if prefix:
            if lines and lines[-1] != "":
                lines.append("")
            lines.append(f"[{prefix}]")
        for key, value in scalars.items():
            lines.append(f"{key} = {_toml_value(value)}")
        for key, value in subtables.items():
            child = f"{prefix}.{key}" if prefix else key
            write_table(child, value)
        for key, values in arrays.items():
            child = f"{prefix}.{key}" if prefix else key
            for item in values:
                if lines and lines[-1] != "":
                    lines.append("")
                lines.append(f"[[{child}]]")
                for item_key, item_value in item.items():
                    if item_value is None:
                        continue
                    lines.append(f"{item_key} = {_toml_value(item_value)}")

    write_table("", data)
    return "\n".join(lines).rstrip() + "\n"


def ensure_parent_dir(path: str | Path) -> Path:
    resolved = Path(path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved
