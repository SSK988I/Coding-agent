"""Persistent user settings with validation and atomic writes."""
from __future__ import annotations

import json
import os
import shutil
import warnings
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from coding_agent.core.config import get_settings_path
from coding_agent.core.providers import normalize_model_id
from agent_core.sandbox import (
    SANDBOX_BACKENDS,
    SANDBOX_FILESYSTEM_MODES,
    SANDBOX_NETWORK_MODES,
    ShellSandboxPolicy,
)


@dataclass
class Settings:
    """Small, stable settings surface required by the first public release."""

    version: int = 1
    default_provider: str | None = None
    default_model: str | None = None
    thinking_level: str | None = None
    theme: str = "dark"
    desktop_permission_mode: str = "ask"
    tui_permission_mode: str = "ask"
    sandbox_enabled: bool = False
    sandbox_filesystem_mode: str = "workspace_write"
    sandbox_network_mode: str = "restricted"
    sandbox_backend: str = "auto"
    sandbox_docker_image: str | None = None
    auto_retry: bool = True
    max_retries: int = 2
    retry_initial_delay: float = 1.0
    retry_max_delay: float = 8.0
    memory_enabled: bool = True
    memory_auto_extract: bool = True
    memory_user_id: str = "local-user"
    memory_max_records: int = 8
    memory_token_budget: int = 800
    # DeepSeek Pro uses native search; Flash uses the standalone DeepSeek Search
    # API with the same key. This backend setting is the non-DeepSeek fallback.
    web_search_enabled: bool = True
    web_search_backend: str = "zhipu-mcp"
    web_search_max_results: int = 5
    web_search_timeout_seconds: float = 30.0


def sandbox_policy_from_settings(settings: Settings) -> ShellSandboxPolicy:
    """Build a validated ``ShellSandboxPolicy`` from persisted user settings."""
    return ShellSandboxPolicy(
        enabled=settings.sandbox_enabled,
        filesystem_mode=settings.sandbox_filesystem_mode,  # type: ignore[arg-type]
        network_mode=settings.sandbox_network_mode,  # type: ignore[arg-type]
        backend=settings.sandbox_backend,  # type: ignore[arg-type]
        docker_image=settings.sandbox_docker_image,
    )


class SettingsManager:
    """Load and save ``settings.json`` without risking partial files."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_settings_path()
        self.settings = Settings()

    def load(self) -> Settings:
        if not self.path.exists():
            self.settings = Settings()
            return self.settings
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("settings root must be a JSON object")
            allowed = {item.name for item in fields(Settings)}
            values = {key: value for key, value in raw.items() if key in allowed}
            self.settings = self._validate(Settings(**values))
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            backup = self._backup_corrupt_file()
            suffix = f"; backup: {backup}" if backup else ""
            warnings.warn(f"Ignoring invalid settings file {self.path}: {exc}{suffix}", stacklevel=2)
            self.settings = Settings()
        return self.settings

    def save(self, settings: Settings | None = None) -> None:
        value = self._validate(settings or self.settings)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps(asdict(value), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.path)
        self.settings = value

    def set_value(self, key: str, raw_value: str) -> Settings:
        """Validate one user-facing value and persist it."""
        if key not in {item.name for item in fields(Settings)} - {"version"}:
            raise ValueError(f"Unknown setting: {key}")

        current = getattr(self.settings, key)
        value: Any = raw_value.strip()
        if isinstance(current, bool):
            normalized = value.lower()
            if normalized not in {"true", "false", "on", "off", "1", "0"}:
                raise ValueError(f"{key} must be true or false")
            value = normalized in {"true", "on", "1"}
        elif isinstance(current, int):
            value = int(value)
        elif isinstance(current, float):
            value = float(value)
        elif value.lower() in {"none", "null", ""}:
            value = None

        if key == "sandbox_filesystem_mode" and isinstance(value, str):
            from agent_core.sandbox import normalize_sandbox_filesystem_mode

            value = normalize_sandbox_filesystem_mode(value)
        elif key == "sandbox_network_mode" and isinstance(value, str):
            from agent_core.sandbox import normalize_sandbox_network_mode

            value = normalize_sandbox_network_mode(value)
        elif key == "sandbox_backend" and isinstance(value, str):
            from agent_core.sandbox import normalize_sandbox_backend

            value = normalize_sandbox_backend(value)

        candidate = Settings(**{**asdict(self.settings), key: value})
        self.save(candidate)
        return self.settings

    @staticmethod
    def _validate(settings: Settings) -> Settings:
        valid_thinking = {None, "off", "minimal", "low", "medium", "high", "xhigh"}
        if settings.thinking_level not in valid_thinking:
            raise ValueError(f"invalid thinking_level: {settings.thinking_level}")
        if settings.default_provider is not None and not isinstance(settings.default_provider, str):
            raise ValueError("default_provider must be a string or null")
        if settings.default_model is not None and not isinstance(settings.default_model, str):
            raise ValueError("default_model must be a string or null")
        settings.default_model = normalize_model_id(
            settings.default_provider or "deepseek", settings.default_model,
        )
        if settings.theme != "dark":
            raise ValueError("theme must currently be 'dark'")
        if settings.desktop_permission_mode not in {"ask", "auto", "full_access"}:
            raise ValueError("desktop_permission_mode must be ask, auto or full_access")
        if settings.tui_permission_mode not in {"ask", "auto", "full_access"}:
            raise ValueError("tui_permission_mode must be ask, auto or full_access")
        if not isinstance(settings.sandbox_enabled, bool):
            raise ValueError("sandbox_enabled must be a boolean")
        if settings.sandbox_filesystem_mode not in SANDBOX_FILESYSTEM_MODES:
            raise ValueError("sandbox_filesystem_mode must be read_only or workspace_write")
        if settings.sandbox_network_mode not in SANDBOX_NETWORK_MODES:
            raise ValueError("sandbox_network_mode must be restricted or allowed")
        if settings.sandbox_backend not in SANDBOX_BACKENDS:
            raise ValueError(f"sandbox_backend must be one of {sorted(SANDBOX_BACKENDS)}")
        if settings.sandbox_docker_image is not None:
            if not isinstance(settings.sandbox_docker_image, str):
                raise ValueError("sandbox_docker_image must be a string or null")
            settings.sandbox_docker_image = settings.sandbox_docker_image.strip() or None
        if not isinstance(settings.auto_retry, bool):
            raise ValueError("auto_retry must be a boolean")
        if isinstance(settings.max_retries, bool) or not 0 <= settings.max_retries <= 10:
            raise ValueError("max_retries must be between 0 and 10")
        if not 0 <= settings.retry_initial_delay <= 60:
            raise ValueError("retry_initial_delay must be between 0 and 60")
        if not 0 <= settings.retry_max_delay <= 300:
            raise ValueError("retry_max_delay must be between 0 and 300")
        if settings.retry_max_delay < settings.retry_initial_delay:
            raise ValueError("retry_max_delay must be >= retry_initial_delay")
        if not isinstance(settings.memory_enabled, bool):
            raise ValueError("memory_enabled must be a boolean")
        if not isinstance(settings.memory_auto_extract, bool):
            raise ValueError("memory_auto_extract must be a boolean")
        if not isinstance(settings.memory_user_id, str) or not settings.memory_user_id.strip():
            raise ValueError("memory_user_id must be a non-empty string")
        settings.memory_user_id = settings.memory_user_id.strip()
        if len(settings.memory_user_id) > 200:
            raise ValueError("memory_user_id must be at most 200 characters")
        if isinstance(settings.memory_max_records, bool) or not 1 <= settings.memory_max_records <= 50:
            raise ValueError("memory_max_records must be between 1 and 50")
        if isinstance(settings.memory_token_budget, bool) or not 100 <= settings.memory_token_budget <= 8000:
            raise ValueError("memory_token_budget must be between 100 and 8000")
        if not isinstance(settings.web_search_enabled, bool):
            raise ValueError("web_search_enabled must be a boolean")
        if settings.web_search_backend != "zhipu-mcp":
            raise ValueError("web_search_backend must currently be 'zhipu-mcp'")
        if (
            isinstance(settings.web_search_max_results, bool)
            or not isinstance(settings.web_search_max_results, int)
            or not 1 <= settings.web_search_max_results <= 10
        ):
            raise ValueError("web_search_max_results must be between 1 and 10")
        if (
            isinstance(settings.web_search_timeout_seconds, bool)
            or not isinstance(settings.web_search_timeout_seconds, (int, float))
            or not 1 <= settings.web_search_timeout_seconds <= 120
        ):
            raise ValueError("web_search_timeout_seconds must be between 1 and 120")
        settings.web_search_timeout_seconds = float(settings.web_search_timeout_seconds)
        return settings

    def _backup_corrupt_file(self) -> Path | None:
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = self.path.with_name(f"{self.path.stem}.corrupt-{stamp}{self.path.suffix}")
            shutil.copy2(self.path, backup)
            return backup
        except OSError:
            return None


__all__ = ["Settings", "SettingsManager", "sandbox_policy_from_settings"]
