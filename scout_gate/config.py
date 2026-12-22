"""Load and validate the TOML config."""

import os
import re
import tomllib
from dataclasses import dataclass

DEFAULT_PATH = os.path.join(os.path.dirname(__file__), "default.toml")
SITE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,40}")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Site:
    name: str
    min_interval_s: float
    trip_minutes: float
    trip_codes: frozenset


@dataclass(frozen=True)
class Config:
    path: str
    state_dir: str
    shared_slots: int
    max_hold_s: float
    sites: dict


def config_path():
    explicit = os.environ.get("SCOUT_GATE_CONFIG")
    if explicit:
        return os.path.expanduser(explicit)
    user = os.path.expanduser("~/.config/scout-gate/config.toml")
    return user if os.path.isfile(user) else DEFAULT_PATH


def _number(value, name, minimum):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value < 1e9:
        raise ConfigError(f"{name} must be a number >= {minimum}")
    return value


def load(path=None):
    path = path or config_path()
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    gate, defaults, listed = (raw.get(k, {}) for k in ("gate", "defaults", "sites"))
    if not all(isinstance(table, dict) for table in (gate, defaults, listed)):
        raise ConfigError(f"{path}: gate, defaults and sites must be tables")
    sites = {}
    for name, own in listed.items():
        if not isinstance(own, dict):
            raise ConfigError(f"sites.{name} must be a table: [sites.{name}]")
        if not SITE_NAME.fullmatch(name):
            raise ConfigError(f"bad site name: {name!r}")
        merged = {**defaults, **own}
        codes = merged.get("trip_codes", [])
        if not isinstance(codes, list) or not all(isinstance(c, str) and c for c in codes):
            raise ConfigError(f"sites.{name}.trip_codes must be a list of strings")
        sites[name] = Site(
            name,
            _number(merged.get("min_interval_s", 2.0), f"sites.{name}.min_interval_s", 0),
            _number(merged.get("trip_minutes", 60), f"sites.{name}.trip_minutes", 0.01),
            frozenset(c.upper() for c in codes),
        )
    if not sites:
        raise ConfigError(f"{path}: no [sites.<name>] section")
    state = os.environ.get("SCOUT_GATE_STATE_DIR") or gate.get("state_dir", "~/.scout-gate")
    return Config(
        path,
        os.path.abspath(os.path.expanduser(state)),
        int(_number(gate.get("shared_slots", 3), "gate.shared_slots", 1)),
        _number(gate.get("max_hold_s", 600), "gate.max_hold_s", 0.1),
        sites,
    )
