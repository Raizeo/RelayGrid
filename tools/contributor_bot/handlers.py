"""Core event handlers: claiming, onboarding, commands, PR tracking, and inactivity."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .commands import extract_linked_issues, parse_command
from .config import BotConfig
from .github_client import GitHubAPIError, GitHubClient, RateLimitError
from .markers import find_marker_comment, format_marker, has_marker
from .policy import (
    classify_issue,
    effective_assignment_limit,
    is_maintainer,
    latest_meaningful_activity,
    parse_github_timestamp,
)

logger = logging.getLogger("contributor_bot.handlers")


@dataclass
class ActionResult:
    handled: bool
    action: str
    details: dict[str, Any] = field(default_factory=dict)


def _assignees(issue: dict[str, Any]) -> list[str]:
    return [str(u["login"]) for u in (issue.get("assignees") or []) if isinstance(u, dict) and u.get("login")]


def _is_bot_author(user: dict[str, Any] | None, cfg: BotConfig) -> bool:
    if not user:
        return True
    login = str(user.get("login") or "").lower()
    user_type = str(user.get("type") or "").lower()
    return user_type == "bot" or login in cfg.bot_logins


def _format_issue_links(issues: list[dict[str, Any]]) -> str:
    return "\n".join(f"- #{item['number']} — {item.get('title', '').strip()}" for item in issues[:10])


def _resolve_active_limit(client: GitHubClient, cfg: BotConfig) -> int:
    state_comments: list[dict[str, Any]] = []
    if cfg.limit_state_issue_number is not None:
        state_comments = client.list_issue_comments(cfg.limit_state_issue_number)
    return effective_assignment_limit(cfg, state_comments)


def _maybe_welcome_first_time_contributor(
    client: GitHubClient,
    cfg: BotConfig,
    issue_number: int,
    username: str,
    existing_comments: list[dict[str, Any]],
    *,
    active_limit: int,
) -> bool:
    if has_marker(existing_comments, event="welcome", user=username.lower()):
        return False
    if client.user_has_prior_interaction(username, current_issue_number=issue_number):
        return False

    marker = format_marker(event="welcome", user=username.lower())
    body = (
        f"{marker}\n"
        f"Welcome to **{cfg.repo_name}**, @{username}! Thanks for jumping in.\n\n"
        f"Before opening a pull request:\n"
        f"- Read [CONTRIBUTING.md]({cfg.contributing_url}) and our [Code of Conduct]({cfg.code_of_conduct_url}).\n"
        f"- Branch from `{cfg.default_branch}` using a focused name (e.g. `feat/short-name` or `fix/short-name`) and reference this issue (`Closes #{issue_number}`).\n"
        f"- Each contributor can hold up to **{active_limit}** active assigned issues at a time in this repository.\n"
        f"- Please share your approach and discuss any significant design changes here before implementing.\n"
    )
    client.create_comment(issue_number, body)
    return True


def _help_message(cfg: BotConfig, active_limit: int) -> str:
    return (
        f"### Contributor Bot Commands ({cfg.repo_name})\n\n"
        f"**Contributor commands**\n"
        f"- `/claim` — request assignment to this issue (natural phrases like *\"I'd like to work on this issue\"* also work)\n"
        f"- `/unclaim` — release your own assignment on this issue\n"
        f"- `/status` — view current assignee, eligibility, SWoC 2027/difficulty labels, and your active count\n"
        f"- `/help` — show this command reference\n\n"
        f"**Maintainer commands** *(authorized maintainers only)*\n"
        f"- `/release @username` — remove `@username` from this issue\n"
        f"- `/override-assign @username` — assign `@username`, bypassing the active-assignment limit\n"
        f"- `/assignment-limit <1-20>` — update the active-assignment limit (currently **{active_limit}**)\n\n"
        f"See [CONTRIBUTING.md]({cfg.contributing_url}) for branch, commit, and PR conventions."
    )


def _earliest_claim_winner(
    comments: list[dict[str, Any]],
    current_comment_id: int | None,
    assignees: list[str],
    cfg: BotConfig,
) -> str | None:
    """Resolve unexpected concurrent double-assignment deterministically by earliest valid claim comment."""
    lowered = {a.lower(): a for a in assignees}
    for comment in sorted(comments, key=lambda c: int(c.get("id") or 0)):
        user = comment.get("user") or {}
        if _is_bot_author(user, cfg):
            continue
        login = str(user.get("login") or "")
        if login.lower() not in lowered:
            continue
        cmd = parse_command(comment.get("body") or "", allow_natural_language=cfg.natural_language_claims)
        if cmd.kind == "claim":
            return lowered[login.lower()]
    if current_comment_id is not None:
        for comment in comments:
            if comment.get("id") == current_comment_id:
                login = str((comment.get("user") or {}).get("login") or "")
                if login.lower() in lowered:
                    return lowered[login.lower()]
    return assignees[0] if assignees else None



def _claim_guide_body() -> str:
    """Build the canonical contributor claim-guide comment shared by new issues and backfill."""
    marker = format_marker(event="claim_guide")
    return (
        f"{marker}\n"
        f"### Interested in contributing?\n\n"
        f"You can request this issue yourself — no need to wait for a maintainer to assign it.\n\n"
        f"- Comment **`/claim`** to request assignment. The bot checks availability and your active-assignment limit.\n"
        f"- Comment **`/help`** to see all contributor commands.\n"
        f"- Comment **`/status`** to check the issue and your current assignments.\n\n"
        f"Please wait for the bot's assignment confirmation before starting work. If you need to step back later, use **`/unclaim`** so someone else can pick it up.\n"
    )


def _post_claim_guide_if_needed(
    client: GitHubClient,
    cfg: BotConfig,
    issue: dict[str, Any],
) -> ActionResult:
    """Evaluate a single issue and post the claim guide once if eligible and unassigned."""
    issue_number = issue.get("number")
    if not issue_number or "pull_request" in issue:
        return ActionResult(False, "missing_or_non_issue")
    if issue.get("state") != "open":
        return ActionResult(False, "issue_not_open", {"issue": issue_number})
    if _assignees(issue):
        return ActionResult(False, "issue_already_assigned", {"issue": issue_number})

    classification = classify_issue(issue, cfg)
    if not classification.eligible:
        return ActionResult(False, "issue_not_claimable", {"issue": issue_number})

    comments = client.list_issue_comments(issue_number)
    if has_marker(comments, event="claim_guide"):
        return ActionResult(False, "claim_guide_already_posted", {"issue": issue_number})

    client.create_comment(issue_number, _claim_guide_body())
    return ActionResult(True, "claim_guide_posted", {"issue": issue_number})


def handle_issue_opened(
    client: GitHubClient,
    cfg: BotConfig,
    event_payload: dict[str, Any],
) -> ActionResult:
    """Show contributors how to claim a newly opened or reopened eligible issue."""
    action = event_payload.get("action")
    if action not in {"opened", "reopened"}:
        return ActionResult(False, "ignored_issue_action", {"action": action})

    issue_stub = event_payload.get("issue") or {}
    issue_number = issue_stub.get("number")
    if not issue_number or "pull_request" in issue_stub:
        return ActionResult(False, "missing_or_non_issue")

    issue = client.get_issue(issue_number)
    if issue is None:
        return ActionResult(False, "issue_not_open", {"issue": issue_number})
    return _post_claim_guide_if_needed(client, cfg, issue)


def handle_claim_guide_backfill(
    client: GitHubClient,
    cfg: BotConfig,
) -> ActionResult:
    """Post claim-guide comments on existing open, eligible, unassigned issues without duplicates.

    Reuses the exact eligibility rules, message body, and `event=claim_guide` marker
    from `handle_issue_opened()`. Never assigns contributors.
    """
    open_issues = client.list_issues(state="open")
    posted: list[int] = []
    skipped: dict[str, int] = {}
    errors: list[dict[str, Any]] = []
    rate_limited = False

    def _record_skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for item in sorted(open_issues, key=lambda it: int(it.get("number") or 0)):
        issue_number = item.get("number")
        if not issue_number or "pull_request" in item:
            _record_skip("missing_or_non_issue")
            continue
        try:
            res = _post_claim_guide_if_needed(client, cfg, item)
        except RateLimitError as exc:
            logger.warning(
                "claim_guide_backfill_rate_limited",
                extra={"issue": issue_number, "status": exc.status},
            )
            errors.append({"issue": issue_number, "status": exc.status})
            rate_limited = True
            break
        except GitHubAPIError as exc:
            logger.warning(
                "claim_guide_backfill_issue_error",
                extra={"issue": issue_number, "status": exc.status},
            )
            errors.append({"issue": issue_number, "status": exc.status})
            continue

        if res.handled:
            posted.append(int(issue_number))
        else:
            _record_skip(res.action)

    return ActionResult(
        handled=bool(posted),
        action="claim_guide_backfill",
        details={
            "scanned": len(open_issues),
            "posted_count": len(posted),
            "posted": posted,
            "skipped": skipped,
            "errors": errors,
            "rate_limited": rate_limited,
        },
    )


def handle_issue_comment(
    client: GitHubClient,
    cfg: BotConfig,
    event_payload: dict[str, Any],
) -> ActionResult:
    """Handle `issue_comment` (`created`) events safely, idempotently, and race-free."""
    action = event_payload.get("action")
    if action != "created":
        return ActionResult(False, "ignored_action", {"action": action})

    issue_stub = event_payload.get("issue") or {}
    comment = event_payload.get("comment") or {}
    issue_number = issue_stub.get("number")
    comment_id = comment.get("id")
    author_obj = comment.get("user") or {}
    author = str(author_obj.get("login") or "")
    author_assoc = comment.get("author_association")
    body = str(comment.get("body") or "")

    if not issue_number or not comment_id or not author:
        return ActionResult(False, "missing_fields")
    if "pull_request" in issue_stub:
        return ActionResult(False, "ignored_pr_comment")
    if _is_bot_author(author_obj, cfg):
        return ActionResult(False, "ignored_bot_comment")

    cmd = parse_command(body, allow_natural_language=cfg.natural_language_claims)
    if cmd.kind == "none":
        return ActionResult(False, "no_command")

    # Fetch fresh issue state and comments — never trust stale webhook snapshot.
    issue = client.get_issue(issue_number)
    if issue is None:
        return ActionResult(False, "issue_not_found", {"issue": issue_number})
    comments = client.list_issue_comments(issue_number)

    # Idempotency: ignore duplicate webhook delivery for the same comment ID.
    if has_marker(comments, event="handled", comment_id=comment_id):
        return ActionResult(False, "duplicate_comment", {"issue": issue_number, "comment_id": comment_id})

    handled_marker = format_marker(event="handled", comment_id=comment_id, cmd=cmd.kind)
    active_limit = _resolve_active_limit(client, cfg)
    current_assignees = _assignees(issue)
    classification = classify_issue(issue, cfg)

    if cmd.kind == "help":
        client.create_comment(issue_number, f"{handled_marker}\n{_help_message(cfg, active_limit)}")
        return ActionResult(True, "help", {"issue": issue_number})

    if cmd.kind == "invalid":
        client.create_comment(
            issue_number,
            f"{handled_marker}\n@{author} {cmd.error}",
        )
        return ActionResult(True, "invalid_command", {"issue": issue_number, "error": cmd.error})

    if cmd.kind == "status":
        assigned_text = ", ".join(f"@{u}" for u in current_assignees) if current_assignees else "Unassigned"
        author_open = client.list_issues(state="open", assignee=author)
        swoc_text = f"`{cfg.swoc_label}`" if classification.is_swoc27 else "General (non-SWoC)"
        diff_text = f"`{classification.difficulty}`" if classification.difficulty else "Unlabeled"
        elig_text = "Eligible" if classification.eligible else f"Not eligible ({classification.ineligibility_reason})"
        client.create_comment(
            issue_number,
            f"{handled_marker}\n"
            f"**Issue #{issue_number} status**\n"
            f"- **Assignee:** {assigned_text}\n"
            f"- **Claiming:** {elig_text}\n"
            f"- **Program:** {swoc_text} · **Difficulty:** {diff_text}\n"
            f"- **Your active assignments (@{author}):** {len(author_open)} / {active_limit}\n",
        )
        return ActionResult(True, "status", {"issue": issue_number})

    if cmd.kind == "unclaim":
        lowered = {u.lower(): u for u in current_assignees}
        if author.lower() not in lowered:
            client.create_comment(
                issue_number,
                f"{handled_marker}\n@{author} you are not currently assigned to #{issue_number}.",
            )
            return ActionResult(True, "unclaim_not_assignee", {"issue": issue_number})
        client.remove_assignees(issue_number, [lowered[author.lower()]])
        if cfg.in_progress_label:
            client.remove_label(issue_number, cfg.in_progress_label)
        if cfg.stale_label:
            client.remove_label(issue_number, cfg.stale_label)
        client.create_comment(
            issue_number,
            f"{handled_marker}\n@{author} has released their assignment on #{issue_number}. This issue is now open for claiming.",
        )
        return ActionResult(True, "unclaimed", {"issue": issue_number, "user": author})

    # --- Privileged maintainer commands ---
    if cmd.kind in {"release", "override_assign", "assignment_limit"}:
        authorized = is_maintainer(
            author,
            author_assoc,
            cfg,
            permission_lookup=client.get_collaborator_permission,
        )
        if not authorized:
            client.create_comment(
                issue_number,
                f"{handled_marker}\n@{author} only authorized maintainers can run `{cmd.raw.split()[0]}`.",
            )
            return ActionResult(True, "unauthorized_command", {"issue": issue_number, "user": author, "cmd": cmd.kind})

        if cmd.kind == "release":
            assert cmd.target_user is not None
            lowered = {u.lower(): u for u in current_assignees}
            if cmd.target_user.lower() not in lowered:
                client.create_comment(
                    issue_number,
                    f"{handled_marker}\n@{cmd.target_user} is not currently assigned to #{issue_number}.",
                )
                return ActionResult(True, "release_not_assigned", {"issue": issue_number, "target": cmd.target_user})
            client.remove_assignees(issue_number, [lowered[cmd.target_user.lower()]])
            if cfg.stale_label:
                client.remove_label(issue_number, cfg.stale_label)
            if cfg.in_progress_label:
                client.remove_label(issue_number, cfg.in_progress_label)
            client.create_comment(
                issue_number,
                f"{handled_marker}\nMaintainer @{author} released @{cmd.target_user} from #{issue_number}.",
            )
            return ActionResult(True, "released", {"issue": issue_number, "target": cmd.target_user, "by": author})

        if cmd.kind == "override_assign":
            assert cmd.target_user is not None
            if issue.get("state") != "open":
                client.create_comment(
                    issue_number,
                    f"{handled_marker}\nCannot assign @{cmd.target_user}: #{issue_number} is closed.",
                )
                return ActionResult(True, "override_closed_issue", {"issue": issue_number})
            others = [u for u in current_assignees if u.lower() != cmd.target_user.lower()]
            if others:
                client.remove_assignees(issue_number, others)
            client.add_assignees(issue_number, [cmd.target_user])
            if cfg.in_progress_label:
                client.add_labels(issue_number, [cfg.in_progress_label])
            if cfg.awaiting_maintainer_label:
                client.remove_label(issue_number, cfg.awaiting_maintainer_label)
            client.create_comment(
                issue_number,
                f"{handled_marker}\nMaintainer @{author} assigned #{issue_number} to @{cmd.target_user} (assignment-limit override applied).",
            )
            return ActionResult(True, "override_assigned", {"issue": issue_number, "target": cmd.target_user, "by": author})

        if cmd.kind == "assignment_limit":
            assert cmd.limit is not None
            persisted_var = client.set_repo_variable("CONTRIBUTOR_BOT_MAX_ASSIGNMENTS", str(cmd.limit))
            limit_marker = format_marker(event="limit_override", limit=cmd.limit, by=author.lower())
            if cfg.limit_state_issue_number is not None and cfg.limit_state_issue_number != issue_number:
                client.create_comment(
                    cfg.limit_state_issue_number,
                    f"{limit_marker}\nActive assignment limit updated to **{cmd.limit}** by @{author}.",
                )
            note = (
                "Persisted to repository variable `CONTRIBUTOR_BOT_MAX_ASSIGNMENTS`."
                if persisted_var
                else "Recorded in issue state markers (update `max_active_assignments` in `.github/contributor-bot.json` or repo variable `CONTRIBUTOR_BOT_MAX_ASSIGNMENTS` for cross-run persistence)."
            )
            client.create_comment(
                issue_number,
                f"{handled_marker}\n{limit_marker}\nMaintainer @{author} updated the active assignment limit to **{cmd.limit}**. {note}",
            )
            return ActionResult(True, "assignment_limit_updated", {"issue": issue_number, "limit": cmd.limit, "persisted_var": persisted_var})

    # --- Contributor `/claim` or natural-language claim ---
    welcomed = False
    if classification.eligible:
        welcomed = _maybe_welcome_first_time_contributor(
            client, cfg, issue_number, author, comments, active_limit=active_limit
        )

    if not classification.eligible:
        client.create_comment(
            issue_number,
            f"{handled_marker}\n@{author} {classification.ineligibility_reason}",
        )
        return ActionResult(True, "claim_ineligible", {"issue": issue_number, "reason": classification.ineligibility_reason})

    if current_assignees:
        if any(u.lower() == author.lower() for u in current_assignees):
            client.create_comment(
                issue_number,
                f"{handled_marker}\n@{author} you are already assigned to #{issue_number}.",
            )
            return ActionResult(True, "claim_already_yours", {"issue": issue_number, "user": author})
        owners = ", ".join(f"@{u}" for u in current_assignees)
        client.create_comment(
            issue_number,
            f"{handled_marker}\n@{author} this issue is already assigned to {owners}. "
            f"Please check other unassigned issues (or ask a maintainer if it appears inactive).",
        )
        return ActionResult(True, "claim_already_assigned", {"issue": issue_number, "assignees": current_assignees})

    # Enforce active assignment limit (skip only via maintainer /override-assign).
    author_open = client.list_issues(state="open", assignee=author)
    if len(author_open) >= active_limit:
        existing_list = _format_issue_links(author_open)
        client.create_comment(
            issue_number,
            f"{handled_marker}\n@{author} you already have **{len(author_open)}** active assigned issues, "
            f"which meets the limit of **{active_limit}** in `{cfg.repo_name}`:\n\n{existing_list}\n\n"
            f"Please finish or `/unclaim` one of them before claiming #{issue_number}. "
            f"A maintainer can run `/override-assign @{author}` if an exception is needed.",
        )
        return ActionResult(True, "claim_limit_reached", {"issue": issue_number, "user": author, "count": len(author_open), "limit": active_limit})

    # Re-fetch immediately before mutation to shrink any race window.
    fresh = client.get_issue(issue_number)
    if fresh is None or fresh.get("state") != "open":
        return ActionResult(False, "issue_closed_during_claim", {"issue": issue_number})
    fresh_assignees = _assignees(fresh)
    if fresh_assignees:
        owners = ", ".join(f"@{u}" for u in fresh_assignees)
        client.create_comment(
            issue_number,
            f"{handled_marker}\n@{author} another contributor ({owners}) claimed #{issue_number} just before this request.",
        )
        return ActionResult(True, "claim_lost_race", {"issue": issue_number, "assignees": fresh_assignees})

    client.add_assignees(issue_number, [author])

    # Read-after-write verification: if two jobs somehow raced across different runs,
    # deterministically retain the earliest valid claimant and roll back the loser.
    verified = client.get_issue(issue_number)
    if verified is not None and not client.dry_run:
        post_assignees = _assignees(verified)
        if len(post_assignees) > 1:
            post_comments = client.list_issue_comments(issue_number)
            winner = _earliest_claim_winner(post_comments, comment_id, post_assignees, cfg)
            if winner and winner.lower() != author.lower():
                client.remove_assignees(issue_number, [author])
                client.create_comment(
                    issue_number,
                    f"{handled_marker}\n@{author} another contributor (@{winner}) claimed #{issue_number} first; your concurrent claim was rolled back.",
                )
                return ActionResult(True, "claim_rolled_back_race", {"issue": issue_number, "winner": winner, "loser": author})
            losers = [u for u in post_assignees if winner and u.lower() != winner.lower()]
            if losers:
                client.remove_assignees(issue_number, losers)

    if cfg.in_progress_label:
        client.add_labels(issue_number, [cfg.in_progress_label])
    if cfg.awaiting_maintainer_label:
        client.remove_label(issue_number, cfg.awaiting_maintainer_label)

    swoc_tag = f" (`{cfg.swoc_label}`)" if classification.is_swoc27 else ""
    diff_tag = f" · Difficulty: `{classification.difficulty}`" if classification.difficulty else ""
    client.create_comment(
        issue_number,
        f"{handled_marker}\n"
        f"Assigned #{issue_number} to @{author}!{swoc_tag}{diff_tag}\n\n"
        f"- Please share a brief plan here before major design changes.\n"
        f"- When ready, open a PR referencing `Closes #{issue_number}`.\n"
        f"- Need to step back? Run `/unclaim` so others can pick it up.\n",
    )
    return ActionResult(
        True,
        "claimed",
        {
            "issue": issue_number,
            "user": author,
            "swoc27": classification.is_swoc27,
            "difficulty": classification.difficulty,
            "welcomed": welcomed,
            "source": cmd.source,
        },
    )


def handle_pull_request(
    client: GitHubClient,
    cfg: BotConfig,
    event_payload: dict[str, Any],
) -> ActionResult:
    """Track linked issues across PR open/reopen/edit/close/merge without premature unassignment."""
    action = event_payload.get("action")
    if action not in {"opened", "reopened", "edited", "ready_for_review", "closed"}:
        return ActionResult(False, "ignored_pr_action", {"action": action})

    pr = event_payload.get("pull_request") or {}
    pr_number = pr.get("number")
    pr_author = str((pr.get("user") or {}).get("login") or "")
    pr_title = str(pr.get("title") or "")
    pr_body = str(pr.get("body") or "")
    merged = bool(pr.get("merged"))
    is_draft = bool(pr.get("draft"))

    if not pr_number or not pr_author:
        return ActionResult(False, "missing_pr_fields")

    linked_issues = extract_linked_issues(pr_title, pr_body)
    if not linked_issues:
        return ActionResult(False, "no_linked_issues", {"pr": pr_number})

    updates: list[dict[str, Any]] = []
    for issue_number in linked_issues:
        issue = client.get_issue(issue_number)
        if issue is None or "pull_request" in issue:
            continue
        comments = client.list_issue_comments(issue_number)
        assignees = _assignees(issue)
        author_matches = any(u.lower() == pr_author.lower() for u in assignees)
        marker = format_marker(event="pr_status", pr=pr_number)

        if action == "closed" and merged:
            status_line = f"PR #{pr_number} by @{pr_author} was **merged**."
            if cfg.pr_open_label:
                client.remove_label(issue_number, cfg.pr_open_label)
            if cfg.stale_label:
                client.remove_label(issue_number, cfg.stale_label)
            if cfg.in_progress_label:
                client.remove_label(issue_number, cfg.in_progress_label)
            if issue.get("state") == "closed":
                status_line += " Issue is now completed."
        elif action == "closed":
            status_line = (
                f"PR #{pr_number} by @{pr_author} was **closed without merging**. "
                f"Assignment is kept unchanged so the contributor can follow up or run `/unclaim`."
            )
            if cfg.pr_open_label:
                client.remove_label(issue_number, cfg.pr_open_label)
        else:
            state_desc = "draft PR" if is_draft else "PR"
            status_line = f"Linked {state_desc} #{pr_number} opened/updated by @{pr_author}."
            if not assignees:
                status_line += " Note: this issue is currently unassigned."
            elif not author_matches:
                owners = ", ".join(f"@{u}" for u in assignees)
                status_line += (
                    f" Note: PR author @{pr_author} differs from current assignee(s) ({owners}). "
                    f"Maintainers may want to verify coordination."
                )
            if cfg.pr_open_label:
                client.add_labels(issue_number, [cfg.pr_open_label])
            if cfg.stale_label:
                client.remove_label(issue_number, cfg.stale_label)

        body = f"{marker}\n**PR tracking update:** {status_line}"
        existing = find_marker_comment(comments, event="pr_status", pr=pr_number)
        if existing is not None:
            if existing.get("body") != body:
                client.update_comment(int(existing["id"]), body)
        else:
            client.create_comment(issue_number, body)

        updates.append(
            {
                "issue": issue_number,
                "pr": pr_number,
                "author_matches_assignee": author_matches,
                "merged": merged,
                "action": action,
            }
        )

    return ActionResult(bool(updates), "pr_tracked", {"pr": pr_number, "updates": updates})


def _assigned_at_for(events: list[dict[str, Any]], assignees: set[str]) -> datetime | None:
    lowered = {a.lower() for a in assignees}
    timestamps: list[datetime] = []
    for ev in events:
        if ev.get("event") != "assigned":
            continue
        assignee = str((ev.get("assignee") or {}).get("login") or "").lower()
        if assignee in lowered:
            ts = parse_github_timestamp(ev.get("created_at"))
            if ts is not None:
                timestamps.append(ts)
    return max(timestamps) if timestamps else None


def handle_inactivity_sweep(
    client: GitHubClient,
    cfg: BotConfig,
    *,
    now: datetime | None = None,
) -> ActionResult:
    """Send polite escalating inactivity reminders without auto-releasing unless explicitly enabled."""
    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    open_issues = client.list_issues(state="open")
    open_prs = client.list_pull_requests(state="open")

    # Index open PRs by linked issue number.
    prs_by_issue: dict[int, list[dict[str, Any]]] = {}
    for pr in open_prs:
        for num in extract_linked_issues(pr.get("title") or "", pr.get("body") or ""):
            prs_by_issue.setdefault(num, []).append(pr)

    actions_taken: list[dict[str, Any]] = []
    policy = cfg.inactivity
    bot_logins = set(cfg.bot_logins)

    for issue in open_issues:
        assignees = _assignees(issue)
        if not assignees:
            continue
        issue_number = int(issue["number"])
        comments = client.list_issue_comments(issue_number)
        events = client.list_issue_events(issue_number)
        assigned_at = _assigned_at_for(events, set(assignees))
        linked_prs = prs_by_issue.get(issue_number, [])

        last_activity = latest_meaningful_activity(
            issue,
            comments,
            linked_prs,
            assignees=set(assignees),
            bot_logins=bot_logins,
            min_substantive_chars=policy.min_substantive_comment_chars,
            assigned_at=assigned_at,
        )
        idle_days = (current_time - last_activity).total_seconds() / 86400.0
        since_key = last_activity.strftime("%Y%m%d")
        mentions = ", ".join(f"@{u}" for u in assignees)

        if policy.auto_release_enabled and idle_days >= policy.auto_release_days:
            if not has_marker(comments, event="inactivity", stage="auto_release", since=since_key):
                client.remove_assignees(issue_number, assignees)
                if cfg.stale_label:
                    client.remove_label(issue_number, cfg.stale_label)
                if cfg.in_progress_label:
                    client.remove_label(issue_number, cfg.in_progress_label)
                marker = format_marker(event="inactivity", stage="auto_release", since=since_key)
                client.create_comment(
                    issue_number,
                    f"{marker}\nReleased {mentions} after **{int(idle_days)} days** without meaningful activity per repository policy. "
                    f"Feel free to comment `/claim` again when you have time to resume.",
                )
                actions_taken.append({"issue": issue_number, "stage": "auto_release", "idle_days": int(idle_days)})
            continue

        if idle_days >= policy.maintainer_notify_days:
            if not has_marker(comments, event="inactivity", stage="maintainer_notice", since=since_key):
                maintainer_pings = " ".join(f"@{m}" for m in cfg.maintainers) or "Maintainers"
                marker = format_marker(event="inactivity", stage="maintainer_notice", since=since_key)
                if cfg.awaiting_maintainer_label:
                    client.add_labels(issue_number, [cfg.awaiting_maintainer_label])
                if cfg.stale_label:
                    client.add_labels(issue_number, [cfg.stale_label])
                client.create_comment(
                    issue_number,
                    f"{marker}\n{maintainer_pings} — #{issue_number} (assigned to {mentions}) has had no meaningful activity for "
                    f"**{int(idle_days)} days**. Auto-release is **disabled** by default; a maintainer can run "
                    f"`/release @{assignees[0]}` if the issue should return to the backlog.",
                )
                actions_taken.append({"issue": issue_number, "stage": "maintainer_notice", "idle_days": int(idle_days)})
            continue

        if idle_days >= policy.second_reminder_days:
            if not has_marker(comments, event="inactivity", stage="reminder_2", since=since_key):
                marker = format_marker(event="inactivity", stage="reminder_2", since=since_key)
                if cfg.stale_label:
                    client.add_labels(issue_number, [cfg.stale_label])
                client.create_comment(
                    issue_number,
                    f"{marker}\nHi {mentions} — friendly second check-in on #{issue_number} "
                    f"(**{int(idle_days)} days** without a substantive update or PR progress). "
                    f"Please share a quick progress note, ask if you're blocked, or run `/unclaim` so someone else can help.",
                )
                actions_taken.append({"issue": issue_number, "stage": "reminder_2", "idle_days": int(idle_days)})
            continue

        if idle_days >= policy.first_reminder_days:
            if not has_marker(comments, event="inactivity", stage="reminder_1", since=since_key):
                marker = format_marker(event="inactivity", stage="reminder_1", since=since_key)
                client.create_comment(
                    issue_number,
                    f"{marker}\nHi {mentions} — checking in on #{issue_number} (**{int(idle_days)} days** since the last meaningful update). "
                    f"Are you still working on this? A brief status update or draft PR keeps it assigned to you.",
                )
                actions_taken.append({"issue": issue_number, "stage": "reminder_1", "idle_days": int(idle_days)})

    return ActionResult(bool(actions_taken), "inactivity_sweep", {"count": len(actions_taken), "actions": actions_taken})
