"""Eligibility, SWoC 2027 label recognition, assignment limits, and authorization."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .config import BotConfig
from .markers import parse_markers

_TRIVIAL_COMMENT_RE = re.compile(
    r"^(?:\+1|bump|ping|up|same|following|subscribed|watching|hi|hello|thanks?|ok|okay|ack|noted|\s|\W)+$",
    re.I,
)


@dataclass(frozen=True)
class IssueClassification:
    is_swoc27: bool
    difficulty: str | None
    eligible: bool
    ineligibility_reason: str | None = None
    labels: tuple[str, ...] = ()


def label_names(issue: dict[str, Any]) -> tuple[str, ...]:
    names: list[str] = []
    for item in issue.get("labels") or []:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
        elif isinstance(item, str):
            names.append(item)
    return tuple(names)


def classify_issue(issue: dict[str, Any], cfg: BotConfig) -> IssueClassification:
    """Evaluate SWoC27 tag, difficulty label, and claiming eligibility."""
    names = label_names(issue)
    lowered = {name.lower() for name in names}

    is_swoc27 = cfg.swoc_label.lower() in lowered
    diff_map = cfg.difficulty_map()
    difficulty = next((diff_map[n] for n in (name.lower() for name in names) if n in diff_map), None)

    if issue.get("state") != "open":
        return IssueClassification(is_swoc27, difficulty, False, "This issue is closed.", names)
    if "pull_request" in issue:
        return IssueClassification(is_swoc27, difficulty, False, "Pull requests cannot be claimed as issues.", names)

    excluded = {lbl.lower() for lbl in cfg.excluded_labels}
    blocked = sorted(name for name in names if name.lower() in excluded)
    if blocked:
        return IssueClassification(
            is_swoc27,
            difficulty,
            False,
            f"This issue is not eligible for automated claiming due to label(s): {', '.join(f'`{b}`' for b in blocked)}.",
            names,
        )

    if cfg.require_eligible_label and cfg.eligible_labels:
        allowed = {lbl.lower() for lbl in cfg.eligible_labels}
        if not (lowered & allowed):
            return IssueClassification(
                is_swoc27,
                difficulty,
                False,
                "This issue does not have an eligible label for automated claiming. A maintainer can assign it manually.",
                names,
            )

    return IssueClassification(is_swoc27, difficulty, True, None, names)


def is_maintainer(
    username: str,
    author_association: str | None,
    cfg: BotConfig,
    *,
    permission_lookup=None,
) -> bool:
    """Verify maintainer authorization without trusting arbitrary comment text."""
    login = (username or "").strip().lower()
    if not login or login in cfg.bot_logins:
        return False
    if login in cfg.maintainers:
        return True
    if author_association and author_association.upper() in {a.upper() for a in cfg.maintainer_associations}:
        return True
    if permission_lookup is not None:
        perm = permission_lookup(username)
        if perm and perm.lower() in {p.lower() for p in cfg.maintainer_permissions}:
            return True
    return False


def effective_assignment_limit(cfg: BotConfig, state_comments: list[dict[str, Any]] | None = None) -> int:
    """Resolve current max active assignments from persisted override marker or config."""
    if state_comments:
        for comment in reversed(state_comments):
            for marker in parse_markers(comment.get("body")):
                if marker.get("event") == "limit_override":
                    raw = marker.get("limit", "")
                    if raw.isdigit() and 1 <= int(raw) <= 20:
                        return int(raw)
    return cfg.max_active_assignments


def parse_github_timestamp(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    normalized = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def is_substantive_comment(body: str | None, *, min_chars: int) -> bool:
    """Filter trivial bumps ('+1', 'ping', 'hi') from meaningful activity checks."""
    if not body:
        return False
    stripped = re.sub(r"<!--.*?-->", "", body, flags=re.S).strip()
    if not stripped:
        return False
    # Slash commands alone are bookkeeping, not substantive engineering progress.
    non_cmd_lines = [line for line in stripped.splitlines() if not line.strip().startswith("/")]
    text = "\n".join(non_cmd_lines).strip()
    if len(text) < min_chars:
        return False
    if _TRIVIAL_COMMENT_RE.fullmatch(text):
        return False
    return True


def latest_meaningful_activity(
    issue: dict[str, Any],
    comments: list[dict[str, Any]],
    linked_prs: list[dict[str, Any]],
    *,
    assignees: set[str],
    bot_logins: set[str],
    min_substantive_chars: int,
    assigned_at: datetime | None = None,
) -> datetime:
    """Return the most recent meaningful activity timestamp relevant to the assignee(s)."""
    candidates: list[datetime] = []
    if assigned_at is not None:
        candidates.append(assigned_at)
    created = parse_github_timestamp(issue.get("created_at"))
    if created is not None:
        candidates.append(created)

    lowered_assignees = {a.lower() for a in assignees}
    for comment in comments:
        author = ((comment.get("user") or {}).get("login") or "").lower()
        if not author or author in bot_logins:
            continue
        if author not in lowered_assignees:
            continue
        if not is_substantive_comment(comment.get("body"), min_chars=min_substantive_chars):
            continue
        ts = parse_github_timestamp(comment.get("updated_at") or comment.get("created_at"))
        if ts is not None:
            candidates.append(ts)

    for pr in linked_prs:
        pr_author = ((pr.get("user") or {}).get("login") or "").lower()
        if pr_author in lowered_assignees or pr.get("state") == "open":
            ts = parse_github_timestamp(pr.get("updated_at") or pr.get("created_at"))
            if ts is not None:
                candidates.append(ts)

    return max(candidates) if candidates else datetime.now(timezone.utc)
