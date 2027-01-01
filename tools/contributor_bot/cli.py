"""CLI entrypoint invoked by GitHub Actions workflows (safe JSON event loading)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from .config import ConfigError, load_config
from .dashboard import write_dashboard
from .github_client import GitHubAPIError, GitHubClient
from .handlers import (
    handle_claim_guide_backfill,
    handle_inactivity_sweep,
    handle_issue_comment,
    handle_issue_opened,
    handle_pull_request,
)


class JsonLogFormatter(logging.Formatter):
    _SAFE_EXTRAS = (
        "event",
        "repo",
        "action",
        "issue",
        "pr",
        "method",
        "path",
        "status",
        "attempt",
        "wait_seconds",
        "var_name",
        "dry_run",
        "count",
    )

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in self._SAFE_EXTRAS:
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload, default=str)


def _configure_logging() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonLogFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(os.getenv("CONTRIBUTOR_BOT_LOG_LEVEL", "INFO").upper())
    root.addHandler(handler)


def _load_event_payload(event_path: str | None) -> dict[str, Any]:
    if not event_path:
        return {}
    path = Path(event_path)
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    logger = logging.getLogger("contributor_bot.cli")

    parser = argparse.ArgumentParser(description="GitHub Contributor Automation Bot")
    parser.add_argument("--config", required=True, help="Path to .github/contributor-bot.json")
    parser.add_argument(
        "--mode",
        required=True,
        choices=("issue_comment", "issue", "backfill_claim_guides", "pull_request", "inactivity", "dashboard"),
    )
    parser.add_argument("--event-path", default=os.getenv("GITHUB_EVENT_PATH"))
    parser.add_argument("--repo", default=os.getenv("GITHUB_REPOSITORY"))
    parser.add_argument("--output-dir", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        logger.error("invalid_config", extra={"event": str(exc)})
        return 2

    repo = args.repo or cfg.repo_name
    token = os.getenv("GITHUB_TOKEN", "")
    dry_run = bool(args.dry_run or cfg.dry_run)
    if not token and not dry_run:
        logger.error("missing_github_token", extra={"repo": repo})
        return 2

    client = GitHubClient(repo=repo, token=token, dry_run=dry_run)
    try:
        if args.mode == "issue_comment":
            result = handle_issue_comment(client, cfg, _load_event_payload(args.event_path))
        elif args.mode == "issue":
            result = handle_issue_opened(client, cfg, _load_event_payload(args.event_path))
        elif args.mode == "backfill_claim_guides":
            result = handle_claim_guide_backfill(client, cfg)
        elif args.mode == "pull_request":
            result = handle_pull_request(client, cfg, _load_event_payload(args.event_path))
        elif args.mode == "inactivity":
            result = handle_inactivity_sweep(client, cfg)
        else:
            out_dir = args.output_dir or cfg.dashboard.output_dir
            stats = write_dashboard(client, cfg, out_dir)
            logger.info("dashboard_generated", extra={"repo": repo, "count": stats["summary"]["active_assignments"]})
            print(json.dumps(stats, indent=2))
            return 0
    except GitHubAPIError as exc:
        logger.error("github_api_error", extra={"repo": repo, "status": exc.status, "method": exc.method, "path": exc.path})
        return 1

    logger.info(
        "bot_finished",
        extra={"repo": repo, "event": args.mode, "action": result.action, "dry_run": dry_run},
    )
    print(json.dumps({"handled": result.handled, "action": result.action, "details": result.details, "dry_run": dry_run}))
    if result.details.get("errors") or result.details.get("rate_limited"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
