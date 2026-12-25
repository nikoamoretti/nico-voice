"""Loads config/*.yaml. Paths and flags are read once and treated as immutable."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]  # .../voice-os
DEFAULT_SOCKET = "~/Library/Application Support/VoiceOS/daemon.sock"


def expand(p: str | os.PathLike[str]) -> str:
    return os.path.expanduser(str(p))


def config_dir() -> Path:
    env = os.environ.get("VOICEOS_CONFIG_DIR")
    return Path(env) if env else REPO_ROOT / "config"


def _load(name: str) -> dict[str, Any]:
    path = config_dir() / name
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@dataclass(frozen=True)
class Config:
    permissions: dict[str, Any]
    models: dict[str, Any]
    aliases: dict[str, Any]
    socket_path: str = field(default_factory=lambda: expand(os.environ.get("VOICEOS_SOCKET", DEFAULT_SOCKET)))

    # --- permissions helpers -------------------------------------------------
    @property
    def flags(self) -> dict[str, bool]:
        return dict(self.permissions.get("feature_flags", {}))

    @property
    def allowed_apps(self) -> list[str]:
        return list(self.permissions.get("allowed_apps", []))

    @property
    def denied_apps(self) -> list[str]:
        return list(self.permissions.get("denied_apps") or [])

    @property
    def denied_bundle_ids(self) -> list[str]:
        return list(self.permissions.get("denied_bundle_ids") or [])

    @property
    def policy_mode(self) -> str:
        """"interactive" only when the file says so and names the apps to keep out; anything else is strict."""
        return "interactive" if self.permissions.get("policy_mode") == "interactive" and self.denied_apps else "strict"

    @property
    def allowed_paths(self) -> list[str]:
        return [expand(p) for p in self.permissions.get("allowed_paths", [])]

    @property
    def denied_paths(self) -> list[str]:
        return [expand(p) for p in self.permissions.get("denied_paths", [])]

    @property
    def allowed_domains(self) -> list[str]:
        return list(self.permissions.get("allowed_domains", []))

    @property
    def taint_sinks(self) -> set[str]:
        return set(self.permissions.get("taint_sinks", []))

    @property
    def safety(self) -> dict[str, Any]:
        return dict(self.permissions.get("safety", {}))

    @property
    def tau(self) -> float:
        return float(self.models.get("tier1", {}).get("tau", self.safety.get("confidence_tau", 0.92)))

    @property
    def snapshot_dir(self) -> str:
        return expand(self.safety.get("snapshot_dir", "~/.voice-os/snapshots"))

    @property
    def offline_only(self) -> bool:
        return bool(self.flags.get("offline_only", False)) or os.environ.get("VOICEOS_OFFLINE") == "1"

    @property
    def speech_stays_here(self) -> bool:
        return self.offline_only or not self.flags.get("enable_deepgram", True)

    def model_path(self, section: str, key: str = "path") -> str:
        return expand(self.models[section][key])


def load_config() -> Config:
    return Config(
        permissions=_load("permissions.yaml"),
        models=_load("models.yaml"),
        aliases=_load("aliases.yaml"),
    )
