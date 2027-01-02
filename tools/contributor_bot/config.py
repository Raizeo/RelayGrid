"""Typed configuration loading and validation for the contributor bot."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when contributor bot configuration is invalid."""


@dataclass(frozen=True)
class InactivityPolicy:
    first_reminder_days: int = 5
    second_reminder_days: int = 8
    maintainer_notify_days: int = 10
    auto_release_enabled: bool = False
    auto_release_days: int = 14
    min_substantive_comment_chars: int = 25


@dataclass(frozen=True)
class DashboardConfig:
    enabled: bool = False
    output_dir: str = "contributor-dashboard"
    title: str = "Contributor Activity"


@dataclass(frozen=True)
class BotConfig:
    repo_name: str
    default_branch: str
    contributing_url: str
    code_of_conduct_url: str
    swoc_label: str = "SWoC27"
    difficulty_labels: tuple[str, ...] = ("easy", "medium", "hard")
    eligible_labels: tuple[str, ...] = ()
    excluded_labels: tuple[str, ...] = ("duplicate", "invalid", "wontfix", "question")
    require_eligible_label: bool = False
    allow_non_swoc_contributors: bool = True
    max_active_assignments: int = 3
    maintainers: tuple[str, ...] = ()
    maintainer_associations: tuple[str, ...] = ("OWNER", "MEMBER", "COLLABORATOR")
    maintainer_permissions: tuple[str, ...] = ("admin", "maintain", "write")
    bot_logins: tuple[str, ...] = ("github-actions[bot]",)
    limit_state_issue_number: int | None = None
    inactivity: InactivityPolicy = field(default_factory=InactivityPolicy)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    dry_run: bool = False
    natural_language_claims: bool = True
    awaiting_maintainer_label: str = ""
    stale_label: str = ""
    in_progress_label: str = ""
    pr_open_label: str = ""

    def difficulty_map(self) -> dict[str, str]:
        """Case-insensitive mapping from label name to canonical repository label."""
        return {label.lower(): label for label in self.difficulty_labels}


def _require_str(data: dict[str, Any], key: str, default: str | None = None) -> str:
    raw = data.get(key, default)
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{key} must be a non-empty string")
    return raw.strip()


def _optional_str(data: dict[str, Any], key: str, default: str = "") -> str:
    raw = data.get(key, default)
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ConfigError(f"{key} must be a string")
    return raw.strip()


def _str_tuple(data: dict[str, Any], key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = data.get(key, list(default))
    if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
        raise ConfigError(f"{key} must be a list of non-empty strings")
    return tuple(item.strip() for item in raw)


def _positive_int(data: dict[str, Any], key: str, default: int, *, minimum: int = 1, maximum: int = 365) -> int:
    raw = data.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"{key} must be an integer")
    if not (minimum <= raw <= maximum):
        raise ConfigError(f"{key} must be between {minimum} and {maximum}")
    return raw


def _bool(data: dict[str, Any], key: str, default: bool) -> bool:
    raw = data.get(key, default)
    if not isinstance(raw, bool):
        raise ConfigError(f"{key} must be a boolean")
    return raw


def parse_config(data: dict[str, Any], *, env: dict[str, str] | None = None) -> BotConfig:
    if not isinstance(data, dict):
        raise ConfigError("configuration root must be a JSON object")

    source_env = os.environ if env is None else env
    inactivity_raw = data.get("inactivity") or {}
    if not isinstance(inactivity_raw, dict):
        raise ConfigError("inactivity must be a JSON object")

    first = _positive_int(inactivity_raw, "first_reminder_days", 5, minimum=1, maximum=180)
    second = _positive_int(inactivity_raw, "second_reminder_days", 8, minimum=1, maximum=180)
    notify = _positive_int(inactivity_raw, "maintainer_notify_days", 10, minimum=1, maximum=180)
    auto_release = _bool(inactivity_raw, "auto_release_enabled", False)
    auto_release_days = _positive_int(inactivity_raw, "auto_release_days", 14, minimum=1, maximum=365)
    min_chars = _positive_int(inactivity_raw, "min_substantive_comment_chars", 25, minimum=1, maximum=1000)

    if not (first < second <= notify):
        raise ConfigError(
            "inactivity thresholds must satisfy first_reminder_days < second_reminder_days <= maintainer_notify_days"
        )
    if auto_release and auto_release_days <= notify:
        raise ConfigError("inactivity.auto_release_days must exceed maintainer_notify_days when auto_release_enabled is true")

    dashboard_raw = data.get("dashboard") or {}
    if not isinstance(dashboard_raw, dict):
        raise ConfigError("dashboard must be a JSON object")

    limit_issue_raw = data.get("limit_state_issue_number")
    limit_issue: int | None = None
    if limit_issue_raw is not None:
        if isinstance(limit_issue_raw, bool) or not isinstance(limit_issue_raw, int) or limit_issue_raw < 1:
            raise ConfigError("limit_state_issue_number must be a positive integer or null")
        limit_issue = limit_issue_raw

    env_limit = source_env.get("CONTRIBUTOR_BOT_MAX_ASSIGNMENTS", "").strip()
    max_assignments = _positive_int(data, "max_active_assignments", 3, minimum=1, maximum=20)
    if env_limit:
        try:
            parsed_limit = int(env_limit)
        except ValueError as exc:
            raise ConfigError("CONTRIBUTOR_BOT_MAX_ASSIGNMENTS must be an integer") from exc
        if not (1 <= parsed_limit <= 20):
            raise ConfigError("CONTRIBUTOR_BOT_MAX_ASSIGNMENTS must be between 1 and 20")
        max_assignments = parsed_limit

    env_dry_run = source_env.get("CONTRIBUTOR_BOT_DRY_RUN", "").strip().lower()
    dry_run = _bool(data, "dry_run", False)
    if env_dry_run in {"1", "true", "yes", "on"}:
        dry_run = True
    elif env_dry_run in {"0", "false", "no", "off"}:
        dry_run = False

    labels_raw = data.get("labels") or {}
    if not isinstance(labels_raw, dict):
        raise ConfigError("labels must be a JSON object")

    return BotConfig(
        repo_name=_require_str(data, "repo_name"),
        default_branch=_require_str(data, "default_branch", "main"),
        contributing_url=_require_str(data, "contributing_url"),
        code_of_conduct_url=_require_str(data, "code_of_conduct_url"),
        swoc_label=_require_str(data, "swoc_label", "SWoC27"),
        difficulty_labels=_str_tuple(data, "difficulty_labels", ("easy", "medium", "hard")),
        eligible_labels=_str_tuple(data, "eligible_labels", ()),
        excluded_labels=_str_tuple(data, "excluded_labels", ("duplicate", "invalid", "wontfix", "question")),
        require_eligible_label=_bool(data, "require_eligible_label", False),
        allow_non_swoc_contributors=_bool(data, "allow_non_swoc_contributors", True),
        max_active_assignments=max_assignments,
        maintainers=tuple(m.lstrip("@").lower() for m in _str_tuple(data, "maintainers", ())),
        maintainer_associations=_str_tuple(data, "maintainer_associations", ("OWNER", "MEMBER", "COLLABORATOR")),
        maintainer_permissions=_str_tuple(data, "maintainer_permissions", ("admin", "maintain", "write")),
        bot_logins=tuple(b.lower() for b in _str_tuple(data, "bot_logins", ("github-actions[bot]",))),
        limit_state_issue_number=limit_issue,
        inactivity=InactivityPolicy(
            first_reminder_days=first,
            second_reminder_days=second,
            maintainer_notify_days=notify,
            auto_release_enabled=auto_release,
            auto_release_days=auto_release_days,
            min_substantive_comment_chars=min_chars,
        ),
        dashboard=DashboardConfig(
            enabled=_bool(dashboard_raw, "enabled", False),
            output_dir=_optional_str(dashboard_raw, "output_dir", "contributor-dashboard") or "contributor-dashboard",
            title=_optional_str(dashboard_raw, "title", "Contributor Activity") or "Contributor Activity",
        ),
        dry_run=dry_run,
        natural_language_claims=_bool(data, "natural_language_claims", True),
        awaiting_maintainer_label=_optional_str(labels_raw, "awaiting_maintainer"),
        stale_label=_optional_str(labels_raw, "stale"),
        in_progress_label=_optional_str(labels_raw, "in_progress"),
        pr_open_label=_optional_str(labels_raw, "pr_open"),
    )


def load_config(path: str | Path, *, env: dict[str, str] | None = None) -> BotConfig:
    cfg_path = Path(path)
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {cfg_path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"configuration file is not valid JSON: {cfg_path}") from exc
    return parse_config(raw, env=env)
