"""Privacy-safe aggregate contributor statistics and zero-build static HTML dashboard."""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import BotConfig
from .github_client import GitHubClient
from .policy import classify_issue


def build_stats(
    client: GitHubClient,
    cfg: BotConfig,
    *,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Compute public, non-ranking aggregate repository contribution statistics."""
    now = (generated_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    open_issues = client.list_issues(state="open")
    closed_issues = client.list_issues(state="closed")
    all_prs = client.list_pull_requests(state="all")

    active_assignments = 0
    unassigned_eligible = 0
    awaiting_maintainers = 0
    swoc_open = 0
    swoc_assigned = 0
    by_difficulty: dict[str, int] = {}
    contributor_active: dict[str, int] = {}
    bot_logins = set(cfg.bot_logins)

    for issue in open_issues:
        cls = classify_issue(issue, cfg)
        assignees = [str(u["login"]) for u in (issue.get("assignees") or []) if isinstance(u, dict) and u.get("login")]
        if cls.is_swoc27:
            swoc_open += 1
            if assignees:
                swoc_assigned += 1
        diff_key = cls.difficulty or "unlabeled"
        by_difficulty[diff_key] = by_difficulty.get(diff_key, 0) + 1
        if assignees:
            active_assignments += 1
            for login in assignees:
                if login.lower() not in bot_logins:
                    contributor_active[login] = contributor_active.get(login, 0) + 1
        elif cls.eligible:
            unassigned_eligible += 1
        if cfg.awaiting_maintainer_label and cfg.awaiting_maintainer_label.lower() in {lbl.lower() for lbl in cls.labels}:
            awaiting_maintainers += 1

    completed_issues = sum(1 for item in closed_issues if item.get("state_reason") != "not_planned")
    swoc_completed = sum(
        1
        for item in closed_issues
        if item.get("state_reason") != "not_planned" and classify_issue(item, cfg).is_swoc27
    )

    open_prs = [pr for pr in all_prs if pr.get("state") == "open"]
    merged_prs = [pr for pr in all_prs if pr.get("merged_at")]

    # Alphabetical order avoids misleading leaderboards or contributor rankings.
    contributors = [
        {"login": login, "active_issues": contributor_active[login]}
        for login in sorted(contributor_active, key=str.lower)
    ]

    return {
        "repository": cfg.repo_name,
        "generated_at": now.isoformat(),
        "swoc_label": cfg.swoc_label,
        "summary": {
            "active_assignments": active_assignments,
            "unassigned_eligible_issues": unassigned_eligible,
            "completed_issues": completed_issues,
            "open_prs": len(open_prs),
            "merged_prs": len(merged_prs),
            "issues_awaiting_maintainers": awaiting_maintainers,
            "swoc27_open": swoc_open,
            "swoc27_assigned": swoc_assigned,
            "swoc27_completed": swoc_completed,
        },
        "open_issues_by_difficulty": dict(sorted(by_difficulty.items())),
        "active_contributors": contributors,
    }


def render_dashboard_html(stats: dict[str, Any], *, title: str) -> str:
    """Render a minimal, dependency-free static HTML view of public aggregate metrics."""
    s = stats["summary"]
    safe_title = html.escape(title)
    safe_repo = html.escape(str(stats["repository"]))
    safe_generated = html.escape(str(stats["generated_at"]))
    safe_swoc = html.escape(str(stats["swoc_label"]))

    diff_rows = "\n".join(
        f"<tr><td>{html.escape(k)}</td><td>{int(v)}</td></tr>"
        for k, v in stats["open_issues_by_difficulty"].items()
    ) or "<tr><td colspan=\"2\">No open issues</td></tr>"

    contrib_rows = "\n".join(
        f"<tr><td>@{html.escape(c['login'])}</td><td>{int(c['active_issues'])}</td></tr>"
        for c in stats["active_contributors"]
    ) or "<tr><td colspan=\"2\">No active assignments</td></tr>"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{safe_title}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 2rem auto; max-width: 900px; padding: 0 1rem; color: #1f2937; background: #f8fafc; }}
    h1 {{ margin-bottom: 0.25rem; }}
    .meta {{ color: #64748b; font-size: 0.9rem; margin-bottom: 1.5rem; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 0.75rem; margin-bottom: 1.5rem; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 0.9rem 1rem; }}
    .label {{ font-size: 0.8rem; color: #64748b; }}
    .value {{ font-size: 1.5rem; font-weight: 700; margin-top: 0.2rem; }}
    table {{ width: 100%; border-collapse: collapse; background: #fff; border: 1px solid #e2e8f0; margin-bottom: 1.5rem; }}
    th, td {{ text-align: left; padding: 0.55rem 0.75rem; border-bottom: 1px solid #e2e8f0; }}
    th {{ background: #f1f5f9; font-weight: 600; }}
  </style>
</head>
<body>
  <h1>{safe_title}</h1>
  <div class="meta">Repository: {safe_repo} · Updated: {safe_generated} · Public aggregate stats only (alphabetical, non-ranking)</div>
  <div class="grid">
    <div class="card"><div class="label">Active assignments</div><div class="value">{int(s['active_assignments'])}</div></div>
    <div class="card"><div class="label">Eligible unassigned</div><div class="value">{int(s['unassigned_eligible_issues'])}</div></div>
    <div class="card"><div class="label">Completed issues</div><div class="value">{int(s['completed_issues'])}</div></div>
    <div class="card"><div class="label">Open PRs</div><div class="value">{int(s['open_prs'])}</div></div>
    <div class="card"><div class="label">Merged PRs</div><div class="value">{int(s['merged_prs'])}</div></div>
    <div class="card"><div class="label">Awaiting maintainers</div><div class="value">{int(s['issues_awaiting_maintainers'])}</div></div>
    <div class="card"><div class="label">{safe_swoc} open</div><div class="value">{int(s['swoc27_open'])}</div></div>
    <div class="card"><div class="label">{safe_swoc} assigned</div><div class="value">{int(s['swoc27_assigned'])}</div></div>
    <div class="card"><div class="label">{safe_swoc} completed</div><div class="value">{int(s['swoc27_completed'])}</div></div>
  </div>
  <h2>Open issues by difficulty</h2>
  <table><thead><tr><th>Difficulty</th><th>Count</th></tr></thead><tbody>{diff_rows}</tbody></table>
  <h2>Contributors with active assignments (alphabetical)</h2>
  <table><thead><tr><th>Contributor</th><th>Active issues</th></tr></thead><tbody>{contrib_rows}</tbody></table>
</body>
</html>
"""


def write_dashboard(client: GitHubClient, cfg: BotConfig, output_dir: str | Path) -> dict[str, Any]:
    stats = build_stats(client, cfg)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "stats.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    (out / "index.html").write_text(render_dashboard_html(stats, title=cfg.dashboard.title), encoding="utf-8")
    return stats
