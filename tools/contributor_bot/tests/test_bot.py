"""Comprehensive unit and integration tests for the GitHub Contributor Automation Bot."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

# Ensure `tools/` is importable whether invoked via unittest or pytest.
TOOLS_DIR = Path(__file__).resolve().parents[2]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from contributor_bot.cli import main as cli_main  # noqa: E402
from contributor_bot.commands import extract_linked_issues, parse_command  # noqa: E402
from contributor_bot.config import ConfigError, parse_config  # noqa: E402
from contributor_bot.dashboard import build_stats, render_dashboard_html  # noqa: E402
from contributor_bot.github_client import GitHubAPIError, GitHubClient, RateLimitError, RetryConfig  # noqa: E402
from contributor_bot.handlers import (  # noqa: E402
    handle_claim_guide_backfill,
    handle_inactivity_sweep,
    handle_issue_comment,
    handle_issue_opened,
    handle_pull_request,
)
from contributor_bot.tests.fake_github import FakeGitHubClient  # noqa: E402


def _make_cfg(**overrides):
    base = {
        "repo_name": "Raizeo/RelayGrid",
        "default_branch": "main",
        "contributing_url": "https://github.com/Raizeo/RelayGrid/blob/main/CONTRIBUTING.md",
        "code_of_conduct_url": "https://github.com/Raizeo/RelayGrid/blob/main/CODE_OF_CONDUCT.md",
        "swoc_label": "SWoC27",
        "difficulty_labels": ["Easy", "Medium", "hard", "advanced"],
        "excluded_labels": ["duplicate", "invalid", "wontfix", "question"],
        "max_active_assignments": 3,
        "maintainers": ["Raizeo"],
        "labels": {
            "awaiting_maintainer": "needs-maintainer",
            "stale": "inactive",
            "in_progress": "in-progress",
            "pr_open": "pr-open",
        },
        "inactivity": {
            "first_reminder_days": 5,
            "second_reminder_days": 8,
            "maintainer_notify_days": 10,
            "auto_release_enabled": False,
            "auto_release_days": 14,
            "min_substantive_comment_chars": 25,
        },
        "dashboard": {"enabled": True, "title": "RelayGrid Contributor Stats"},
    }
    base.update(overrides)
    return parse_config(base, env={})


def _comment_event(issue_number: int, user: str, body: str, *, comment_id: int = 101, assoc: str = "NONE"):
    return {
        "action": "created",
        "issue": {"number": issue_number},
        "comment": {
            "id": comment_id,
            "user": {"login": user, "type": "User"},
            "body": body,
            "author_association": assoc,
        },
    }


def _pr_event(pr_number: int, author: str, title: str, body: str, *, action: str = "opened", merged: bool = False, draft: bool = False):
    return {
        "action": action,
        "pull_request": {
            "number": pr_number,
            "user": {"login": author, "type": "User"},
            "title": title,
            "body": body,
            "merged": merged,
            "draft": draft,
        },
    }


class CommandParserTests(unittest.TestCase):
    def test_slash_and_natural_language_claims(self) -> None:
        self.assertEqual(parse_command("/claim").kind, "claim")
        self.assertEqual(parse_command("I'd like to work on this issue").kind, "claim")
        self.assertEqual(parse_command("I would like to take this up!").kind, "claim")
        self.assertEqual(parse_command("Can I work on this issue?").kind, "claim")
        self.assertEqual(parse_command("Please assign this to me").kind, "claim")

    def test_negation_and_code_blocks_do_not_trigger(self) -> None:
        self.assertEqual(parse_command("I'm not interested in working on this issue").kind, "none")
        self.assertEqual(parse_command("```text\n/claim\n```").kind, "none")
        self.assertEqual(parse_command("> /claim\nJust quoting the bot docs.").kind, "none")

    def test_invalid_commands_and_argument_validation(self) -> None:
        self.assertEqual(parse_command("/claim extra").kind, "invalid")
        self.assertEqual(parse_command("/release").kind, "invalid")
        self.assertEqual(parse_command("/release bad user").kind, "invalid")
        self.assertEqual(parse_command("/release @alice!").kind, "invalid")
        self.assertEqual(parse_command("/assignment-limit 0").kind, "invalid")
        self.assertEqual(parse_command("/assignment-limit 99").kind, "invalid")
        self.assertEqual(parse_command("/assignment-limit abc").kind, "invalid")
        self.assertEqual(parse_command("/unassign").kind, "invalid")

    def test_valid_maintainer_commands(self) -> None:
        rel = parse_command("/release @alice")
        self.assertEqual((rel.kind, rel.target_user), ("release", "alice"))
        ov = parse_command("/override-assign bob-dev")
        self.assertEqual((ov.kind, ov.target_user), ("override_assign", "bob-dev"))
        lim = parse_command("/assignment-limit 2")
        self.assertEqual((lim.kind, lim.limit), ("assignment_limit", 2))

    def test_extract_linked_issues(self) -> None:
        self.assertEqual(
            extract_linked_issues("fix: resolve crash (Closes #42)", "Also fixes Raizeo/RelayGrid#105 and ref #42."),
            [42, 105],
        )
        self.assertEqual(extract_linked_issues("chore: docs", "```\nCloses #999\n```"), [])


class NewIssueGuidanceTests(unittest.TestCase):
    def test_new_eligible_unassigned_issue_gets_claim_instructions_once(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(9, title="Add retry support", labels=["SWoC27", "easy"])
        event = {"action": "opened", "issue": {"number": 9}}

        first = handle_issue_opened(gh, cfg, event)
        second = handle_issue_opened(gh, cfg, event)

        self.assertEqual(first.action, "claim_guide_posted")
        self.assertEqual(second.action, "claim_guide_already_posted")
        self.assertEqual(gh.issues[9]["assignees"], [])
        bot_comments = [c for c in gh.comments[9] if c["user"]["type"] == "Bot"]
        self.assertEqual(len(bot_comments), 1)
        self.assertIn("/claim", bot_comments[0]["body"])
        self.assertIn("/help", bot_comments[0]["body"])
        self.assertIn("wait for the bot's assignment confirmation", bot_comments[0]["body"])

    def test_assigned_or_ineligible_issue_does_not_get_claim_instructions(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(10, assignees=["alice"])
        gh.seed_issue(11, labels=["duplicate"])

        assigned = handle_issue_opened(gh, cfg, {"action": "opened", "issue": {"number": 10}})
        excluded = handle_issue_opened(gh, cfg, {"action": "opened", "issue": {"number": 11}})

        self.assertEqual(assigned.action, "issue_already_assigned")
        self.assertEqual(excluded.action, "issue_not_claimable")
        self.assertEqual(gh.comments[10], [])
        self.assertEqual(gh.comments[11], [])


class ClaimAndOnboardingTests(unittest.TestCase):
    def test_first_successful_claim_and_first_time_welcome(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(10, labels=["SWoC27", "enhancement", "Medium"])
        comment = gh.seed_comment(10, "alice", "I'd like to work on this issue", comment_id=201)

        res = handle_issue_comment(gh, cfg, _comment_event(10, "alice", comment["body"], comment_id=201))
        self.assertTrue(res.handled)
        self.assertEqual(res.action, "claimed")
        self.assertTrue(res.details["swoc27"])
        self.assertEqual(res.details["difficulty"], "Medium")
        self.assertTrue(res.details["welcomed"])
        self.assertEqual([u["login"] for u in gh.issues[10]["assignees"]], ["alice"])
        # Welcome + claim confirmation = 2 bot comments
        bot_bodies = [c["body"] for c in gh.comments[10] if c["user"]["type"] == "Bot"]
        self.assertEqual(len(bot_bodies), 2)
        self.assertIn("CONTRIBUTING.md", bot_bodies[0])
        self.assertIn("SWoC27", bot_bodies[1])

    def test_general_non_swoc_contributor_and_returning_user_no_repeat_welcome(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.prior_users.add("bob")
        gh.seed_issue(11, labels=["bug", "hard"])

        res = handle_issue_comment(gh, cfg, _comment_event(11, "bob", "/claim", comment_id=202))
        self.assertEqual(res.action, "claimed")
        self.assertFalse(res.details["swoc27"])
        self.assertFalse(res.details["welcomed"])
        self.assertEqual([u["login"] for u in gh.issues[11]["assignees"]], ["bob"])

    def test_already_assigned_issue_is_rejected(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(12, labels=["SWoC27"], assignees=["alice"])

        res = handle_issue_comment(gh, cfg, _comment_event(12, "bob", "/claim", comment_id=203))
        self.assertEqual(res.action, "claim_already_assigned")
        self.assertEqual([u["login"] for u in gh.issues[12]["assignees"]], ["alice"])

    def test_simultaneous_claim_post_write_race_rolls_back_later_claimant(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(13, labels=["SWoC27", "Medium"])
        gh.seed_comment(13, "alice", "/claim", comment_id=10)
        gh.seed_comment(13, "bob", "/claim", comment_id=20)
        gh.prior_users.update({"alice", "bob"})

        # Simulate alice finishing assignment right after bob's POST /assignees call.
        def sneaky_alice(client, issue_num, _assignees):
            client.issues[issue_num]["assignees"].append({"login": "alice"})

        gh.after_assign_hook = sneaky_alice
        res = handle_issue_comment(gh, cfg, _comment_event(13, "bob", "/claim", comment_id=20))
        self.assertEqual(res.action, "claim_rolled_back_race")
        self.assertEqual(res.details["winner"], "alice")
        self.assertEqual([u["login"] for u in gh.issues[13]["assignees"]], ["alice"])

    def test_simultaneous_claim_pre_write_refetch_loses_cleanly(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(15, labels=["SWoC27", "Medium"])
        gh.prior_users.add("bob")

        # Simulate alice winning between initial check and immediate pre-write re-fetch.
        orig_get = gh.get_issue
        calls = {"n": 0}

        def racy_get(issue_num):
            calls["n"] += 1
            if calls["n"] == 2:
                gh.issues[issue_num]["assignees"] = [{"login": "alice"}]
            return orig_get(issue_num)

        gh.get_issue = racy_get
        res = handle_issue_comment(gh, cfg, _comment_event(15, "bob", "/claim", comment_id=21))
        self.assertEqual(res.action, "claim_lost_race")
        self.assertEqual([u["login"] for u in gh.issues[15]["assignees"]], ["alice"])

    def test_duplicate_webhook_comment_is_idempotent(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.prior_users.add("alice")
        gh.seed_issue(14, labels=["SWoC27"])
        ev = _comment_event(14, "alice", "/claim", comment_id=300)

        first = handle_issue_comment(gh, cfg, ev)
        second = handle_issue_comment(gh, cfg, ev)
        self.assertEqual(first.action, "claimed")
        self.assertFalse(second.handled)
        self.assertEqual(second.action, "duplicate_comment")
        bot_comments = [c for c in gh.comments[14] if c["user"]["type"] == "Bot"]
        self.assertEqual(len(bot_comments), 1)

    def test_assignment_limit_reached_lists_existing_issues(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.prior_users.add("alice")
        gh.seed_issue(1, title="First", assignees=["alice"])
        gh.seed_issue(2, title="Second", assignees=["alice"])
        gh.seed_issue(3, title="Third", assignees=["alice"])
        gh.seed_issue(4, title="Fourth", labels=["SWoC27"])

        res = handle_issue_comment(gh, cfg, _comment_event(4, "alice", "/claim", comment_id=401))
        self.assertEqual(res.action, "claim_limit_reached")
        self.assertEqual(gh.issues[4]["assignees"], [])
        reply = gh.comments[4][-1]["body"]
        self.assertIn("#1 — First", reply)
        self.assertIn("#2 — Second", reply)
        self.assertIn("#3 — Third", reply)

    def test_excluded_label_and_closed_issue_rejected(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.prior_users.add("alice")
        gh.seed_issue(20, labels=["duplicate"])
        gh.seed_issue(21, state="closed")

        self.assertEqual(handle_issue_comment(gh, cfg, _comment_event(20, "alice", "/claim", comment_id=501)).action, "claim_ineligible")
        self.assertEqual(handle_issue_comment(gh, cfg, _comment_event(21, "alice", "/claim", comment_id=502)).action, "claim_ineligible")

    def test_contributor_unclaim_status_and_help(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(30, labels=["SWoC27", "hard"], assignees=["alice"])

        self.assertEqual(handle_issue_comment(gh, cfg, _comment_event(30, "bob", "/unclaim", comment_id=601)).action, "unclaim_not_assignee")
        self.assertEqual(handle_issue_comment(gh, cfg, _comment_event(30, "alice", "/status", comment_id=602)).action, "status")
        self.assertEqual(handle_issue_comment(gh, cfg, _comment_event(30, "alice", "/help", comment_id=603)).action, "help")
        self.assertEqual(handle_issue_comment(gh, cfg, _comment_event(30, "alice", "/unclaim", comment_id=604)).action, "unclaimed")
        self.assertEqual(gh.issues[30]["assignees"], [])


class ClaimGuideBackfillTests(unittest.TestCase):
    def test_backfill_posts_only_on_eligible_unassigned_open_issues_and_is_idempotent(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        # Eligible unassigned open issues
        gh.seed_issue(101, labels=["SWoC27", "enhancement", "Medium"])
        gh.seed_issue(102, labels=["bug", "hard"])
        # Already has claim-guide marker
        gh.seed_issue(103, labels=["SWoC27"])
        gh.seed_comment(103, "github-actions[bot]", "<!-- contributor-bot:v1 event=claim_guide -->\nExisting guide")
        # Already assigned
        gh.seed_issue(104, labels=["SWoC27"], assignees=["alice"])
        # Closed issue
        gh.seed_issue(105, state="closed", labels=["SWoC27"])
        # Pull request masquerading in issues dict
        pr_item = gh.seed_issue(106, labels=["SWoC27"])
        pr_item["pull_request"] = {"url": "https://api.github.com/repos/Raizeo/RelayGrid/pulls/106"}
        # Ineligible excluded label
        gh.seed_issue(107, labels=["duplicate"])

        # Capture canonical message from handle_issue_opened for parity check
        gh_new = FakeGitHubClient()
        gh_new.seed_issue(200, labels=["SWoC27"])
        handle_issue_opened(gh_new, cfg, {"action": "opened", "issue": {"number": 200}})
        expected_body = gh_new.comments[200][0]["body"]

        first = handle_claim_guide_backfill(gh, cfg)
        self.assertTrue(first.handled)
        self.assertEqual(first.action, "claim_guide_backfill")
        self.assertEqual(first.details["posted"], [101, 102])
        self.assertEqual(first.details["posted_count"], 2)
        self.assertEqual(first.details["skipped"]["claim_guide_already_posted"], 1)
        self.assertEqual(first.details["skipped"]["issue_already_assigned"], 1)
        self.assertEqual(first.details["skipped"]["issue_not_claimable"], 1)
        self.assertEqual(first.details["errors"], [])
        self.assertFalse(first.details["rate_limited"])
        # Exact same message as issue-opened handler
        self.assertEqual(gh.comments[101][0]["body"], expected_body)
        self.assertEqual(gh.comments[102][0]["body"], expected_body)
        # Never assigns contributors
        assign_mutations = [m for m in gh.mutations if m[0] == "add_assignees"]
        self.assertEqual(assign_mutations, [])
        # Closed, assigned, PR, ineligible, and already-guided issues untouched
        self.assertEqual(len(gh.comments[103]), 1)
        self.assertEqual(gh.comments[104], [])
        self.assertEqual(gh.comments[105], [])
        self.assertEqual(gh.comments[106], [])
        self.assertEqual(gh.comments[107], [])

        # Repeated run creates zero duplicates
        second = handle_claim_guide_backfill(gh, cfg)
        self.assertFalse(second.handled)
        self.assertEqual(second.details["posted"], [])
        self.assertEqual(second.details["skipped"]["claim_guide_already_posted"], 3)
        self.assertEqual(len(gh.comments[101]), 1)
        self.assertEqual(len(gh.comments[102]), 1)

    def test_backfill_paginates_across_multiple_pages_and_skips_prs(self) -> None:
        cfg = _make_cfg()
        client = GitHubClient("Raizeo/RelayGrid", "dummy-token", retry=RetryConfig(max_retries=0))

        # Page 1: 100 items (99 PRs + 1 eligible issue #1)
        page1 = [
            {"number": i, "state": "open", "labels": [], "assignees": [], "pull_request": {"url": f"pr/{i}"}}
            for i in range(2, 101)
        ] + [{"number": 1, "state": "open", "labels": [{"name": "SWoC27"}], "assignees": []}]
        # Page 2: 1 eligible issue #101 (short page terminates pagination)
        page2 = [{"number": 101, "state": "open", "labels": [{"name": "bug"}], "assignees": []}]

        responses = []
        for payload in (page1, page2, [], {"id": 1}, [], {"id": 2}):
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps(payload).encode("utf-8")
            resp.headers = {}
            responses.append(resp)

        with mock.patch("urllib.request.urlopen", side_effect=responses) as patched:
            res = handle_claim_guide_backfill(client, cfg)

        self.assertEqual(res.details["scanned"], 2)
        self.assertEqual(res.details["posted"], [1, 101])
        # Verify both page=1 and page=2 were fetched
        called_urls = [call.args[0].full_url for call in patched.call_args_list]
        self.assertTrue(any("page=1" in u for u in called_urls))
        self.assertTrue(any("page=2" in u for u in called_urls))

    def test_backfill_handles_per_issue_api_error_and_continues(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(1, labels=["SWoC27"])
        gh.seed_issue(2, labels=["SWoC27"])
        gh.seed_issue(3, labels=["SWoC27"])

        orig_create = gh.create_comment

        def flaky_create(issue_number: int, body: str):
            if issue_number == 2:
                raise GitHubAPIError(403, "Issue is locked", method="POST", path="/issues/2/comments")
            return orig_create(issue_number, body)

        gh.create_comment = flaky_create
        res = handle_claim_guide_backfill(gh, cfg)
        self.assertEqual(res.details["posted"], [1, 3])
        self.assertEqual(res.details["errors"], [{"issue": 2, "status": 403}])
        self.assertFalse(res.details["rate_limited"])

    def test_backfill_stops_safely_on_rate_limit(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(1, labels=["SWoC27"])
        gh.seed_issue(2, labels=["SWoC27"])
        gh.seed_issue(3, labels=["SWoC27"])

        orig_create = gh.create_comment

        def limited_create(issue_number: int, body: str):
            if issue_number == 2:
                raise RateLimitError(429, "secondary rate limit", method="POST", path="/issues/2/comments")
            return orig_create(issue_number, body)

        gh.create_comment = limited_create
        res = handle_claim_guide_backfill(gh, cfg)
        self.assertEqual(res.details["posted"], [1])
        self.assertTrue(res.details["rate_limited"])
        self.assertEqual(res.details["errors"], [{"issue": 2, "status": 429}])
        self.assertEqual(gh.comments[3], [])

    def test_cli_backfill_dry_run_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps({
                "repo_name": "Raizeo/RelayGrid",
                "default_branch": "main",
                "contributing_url": "https://example.com/CONTRIBUTING.md",
                "code_of_conduct_url": "https://example.com/CODE_OF_CONDUCT.md",
            }))
            fake_resp = mock.MagicMock()
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.read.return_value = json.dumps([
                {"number": 42, "state": "open", "labels": [{"name": "SWoC27"}], "assignees": []}
            ]).encode("utf-8")
            fake_resp.headers = {}
            empty_comments = mock.MagicMock()
            empty_comments.__enter__.return_value = empty_comments
            empty_comments.read.return_value = b"[]"
            empty_comments.headers = {}
            with mock.patch("urllib.request.urlopen", side_effect=[fake_resp, empty_comments]):
                code = cli_main(["--config", str(cfg_path), "--mode", "backfill_claim_guides", "--dry-run"])
        self.assertEqual(code, 0)


class MaintainerCommandTests(unittest.TestCase):
    def test_unauthorized_user_cannot_run_privileged_commands(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(40, assignees=["alice"])

        for cid, body in ((701, "/release @alice"), (702, "/override-assign @eve"), (703, "/assignment-limit 10")):
            res = handle_issue_comment(gh, cfg, _comment_event(40, "eve", body, comment_id=cid, assoc="NONE"))
            self.assertEqual(res.action, "unauthorized_command")
        self.assertEqual([u["login"] for u in gh.issues[40]["assignees"]], ["alice"])
        self.assertEqual(gh.variables, {})

    def test_authorized_maintainer_override_release_and_limit(self) -> None:
        cfg = _make_cfg(limit_state_issue_number=99)
        gh = FakeGitHubClient()
        gh.seed_issue(99, title="Bot Config State")
        gh.seed_issue(1, assignees=["alice"])
        gh.seed_issue(2, assignees=["alice"])
        gh.seed_issue(3, assignees=["alice"])
        gh.seed_issue(4, labels=["SWoC27"])

        r1 = handle_issue_comment(gh, cfg, _comment_event(4, "Raizeo", "/override-assign @alice", comment_id=801, assoc="OWNER"))
        self.assertEqual(r1.action, "override_assigned")
        self.assertEqual([u["login"] for u in gh.issues[4]["assignees"]], ["alice"])

        r2 = handle_issue_comment(gh, cfg, _comment_event(4, "Raizeo", "/release @alice", comment_id=802, assoc="OWNER"))
        self.assertEqual(r2.action, "released")
        self.assertEqual(gh.issues[4]["assignees"], [])

        r3 = handle_issue_comment(gh, cfg, _comment_event(4, "Raizeo", "/assignment-limit 2", comment_id=803, assoc="OWNER"))
        self.assertEqual(r3.action, "assignment_limit_updated")
        self.assertEqual(gh.variables["CONTRIBUTOR_BOT_MAX_ASSIGNMENTS"], "2")

        # Subsequent claim respects the persisted limit override (2)
        gh.prior_users.add("alice")
        r4 = handle_issue_comment(gh, cfg, _comment_event(4, "alice", "/claim", comment_id=804))
        self.assertEqual(r4.action, "claim_limit_reached")
        self.assertEqual(r4.details["limit"], 2)


class PullRequestTrackingTests(unittest.TestCase):
    def test_pr_open_mismatch_merge_and_close_without_merge(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(50, assignees=["alice"], labels=["SWoC27", "in-progress"])

        # Matching author opens PR -> keeps assignment, adds pr-open label
        r_open = handle_pull_request(gh, cfg, _pr_event(101, "alice", "feat: implement #50", "Closes #50"))
        self.assertTrue(r_open.handled)
        self.assertTrue(r_open.details["updates"][0]["author_matches_assignee"])
        self.assertEqual([u["login"] for u in gh.issues[50]["assignees"]], ["alice"])
        self.assertIn("pr-open", [lbl["name"] for lbl in gh.issues[50]["labels"]])

        # Author edits PR -> updates existing comment in place (no comment spam!)
        handle_pull_request(gh, cfg, _pr_event(101, "alice", "feat: ready", "Closes #50", action="edited", draft=False))
        self.assertEqual(len(gh.comments[50]), 1)

        # Different author opens PR -> notes mismatch clearly without unassigning alice
        r_other = handle_pull_request(gh, cfg, _pr_event(102, "bob", "fix: alt", "Fixes #50"))
        self.assertFalse(r_other.details["updates"][0]["author_matches_assignee"])
        self.assertIn("differs from current assignee", gh.comments[50][-1]["body"])

        # Closing PR without merging keeps alice assigned
        handle_pull_request(gh, cfg, _pr_event(101, "alice", "feat: ready", "Closes #50", action="closed", merged=False))
        self.assertEqual([u["login"] for u in gh.issues[50]["assignees"]], ["alice"])
        self.assertIn("closed without merging", gh.comments[50][0]["body"])

        # Merging PR cleans up in-progress / pr-open labels
        gh.issues[50]["state"] = "closed"
        handle_pull_request(gh, cfg, _pr_event(102, "bob", "fix: alt", "Fixes #50", action="closed", merged=True))
        self.assertIn("merged", gh.comments[50][-1]["body"])
        self.assertNotIn("in-progress", [lbl["name"] for lbl in gh.issues[50]["labels"]])


class InactivitySweepTests(unittest.TestCase):
    def test_escalating_reminders_ignore_trivial_bumps_and_never_auto_release(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        base = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
        gh.seed_issue(60, assignees=["alice"], created_at=base.isoformat())
        # Trivial bump at day 4 must NOT reset inactivity timer.
        gh.seed_comment(60, "alice", "+1", created_at=(base + timedelta(days=4)).isoformat())

        r1 = handle_inactivity_sweep(gh, cfg, now=base + timedelta(days=5, hours=1))
        self.assertEqual(r1.details["actions"][0]["stage"], "reminder_1")
        # Duplicate sweep same stage is idempotent
        r1_dup = handle_inactivity_sweep(gh, cfg, now=base + timedelta(days=6))
        self.assertEqual(r1_dup.details["count"], 0)

        r2 = handle_inactivity_sweep(gh, cfg, now=base + timedelta(days=8, hours=1))
        self.assertEqual(r2.details["actions"][0]["stage"], "reminder_2")

        r3 = handle_inactivity_sweep(gh, cfg, now=base + timedelta(days=10, hours=1))
        self.assertEqual(r3.details["actions"][0]["stage"], "maintainer_notice")
        self.assertEqual([u["login"] for u in gh.issues[60]["assignees"]], ["alice"])
        self.assertIn("needs-maintainer", [lbl["name"] for lbl in gh.issues[60]["labels"]])

    def test_substantive_comment_or_linked_pr_prevents_reminder(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        base = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
        gh.seed_issue(61, assignees=["alice"], created_at=base.isoformat())
        gh.seed_comment(61, "alice", "Completed the schema migration and am now adding PostgreSQL concurrency tests.", created_at=(base + timedelta(days=4)).isoformat())

        res = handle_inactivity_sweep(gh, cfg, now=base + timedelta(days=7))
        self.assertEqual(res.details["count"], 0)

    def test_auto_release_only_when_explicitly_enabled(self) -> None:
        cfg = _make_cfg(
            inactivity={
                "first_reminder_days": 5,
                "second_reminder_days": 8,
                "maintainer_notify_days": 10,
                "auto_release_enabled": True,
                "auto_release_days": 14,
            }
        )
        gh = FakeGitHubClient()
        base = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
        gh.seed_issue(62, assignees=["alice"], created_at=base.isoformat())

        res = handle_inactivity_sweep(gh, cfg, now=base + timedelta(days=15))
        self.assertEqual(res.details["actions"][0]["stage"], "auto_release")
        self.assertEqual(gh.issues[62]["assignees"], [])


class GitHubClientAndDashboardTests(unittest.TestCase):
    def test_retry_and_rate_limit_handling(self) -> None:
        slept: list[float] = []
        client = GitHubClient(
            "Raizeo/RelayGrid",
            "dummy-token",
            retry=RetryConfig(max_retries=2, base_delay_seconds=0.1, max_delay_seconds=1.0),
            sleep_fn=slept.append,
        )

        # First call returns 429 with Retry-After: 1, second succeeds with JSON.
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/Raizeo/RelayGrid/issues/1",
            429,
            "Too Many Requests",
            {"Retry-After": "1"},
            io.BytesIO(b'{"message": "secondary rate limit"}'),
        )
        ok_resp = mock.MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b'{"number": 1}'
        ok_resp.headers = {}

        with mock.patch("urllib.request.urlopen", side_effect=[err, ok_resp]):
            data = client.get_issue(1)
        self.assertEqual(data, {"number": 1})
        self.assertEqual(slept, [1.0])

        # Exhausted retries with 429 raise RateLimitError.
        with mock.patch("urllib.request.urlopen", side_effect=[err, err, err]):
            with self.assertRaises(RateLimitError):
                client.get_issue(1)

        # Secondary 403 rate limit (x-ratelimit-remaining: 0) is also retried as RateLimitError.
        err_403 = urllib.error.HTTPError(
            "https://api.github.com/repos/Raizeo/RelayGrid/issues/1",
            403,
            "Forbidden",
            {"x-ratelimit-remaining": "0", "retry-after": "1"},
            io.BytesIO(b'{"message": "API rate limit exceeded"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=[err_403, ok_resp]):
            self.assertEqual(client.get_issue(1), {"number": 1})

    def test_non_retryable_error_fails_fast(self) -> None:
        client = GitHubClient("Raizeo/RelayGrid", "dummy-token", retry=RetryConfig(max_retries=3))
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/Raizeo/RelayGrid/issues/1",
            422,
            "Unprocessable Entity",
            {},
            io.BytesIO(b'{"message": "Validation Failed"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=[err]) as patched:
            with self.assertRaises(GitHubAPIError) as ctx:
                client.get_issue(1)
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(ctx.exception.status, 422)

    def test_dry_run_performs_zero_mutations(self) -> None:
        client = GitHubClient("Raizeo/RelayGrid", "", dry_run=True)
        with mock.patch("urllib.request.urlopen") as patched:
            res = client.create_comment(1, "hello")
        self.assertTrue(res["dry_run"])
        patched.assert_not_called()

    def test_dashboard_stats_and_html_escaping(self) -> None:
        cfg = _make_cfg()
        gh = FakeGitHubClient()
        gh.seed_issue(1, labels=["SWoC27", "hard"], assignees=["alice"])
        gh.seed_issue(2, labels=["SWoC27", "Medium", "needs-maintainer"])
        gh.seed_issue(3, state="closed", state_reason="completed", labels=["SWoC27"])
        gh.seed_pr(10, "alice", "fix", "Closes #1", state="open")
        gh.seed_pr(11, "bob", "feat", "Closes #3", state="closed", merged=True)

        stats = build_stats(gh, cfg, generated_at=datetime(2027, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(stats["summary"]["active_assignments"], 1)
        self.assertEqual(stats["summary"]["swoc27_completed"], 1)
        self.assertEqual(stats["summary"]["issues_awaiting_maintainers"], 1)
        self.assertEqual(stats["summary"]["merged_prs"], 1)
        rendered = render_dashboard_html(stats, title="<script>alert(1)</script>")
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)

    def test_config_validation_rejects_invalid_thresholds(self) -> None:
        with self.assertRaises(ConfigError):
            _make_cfg(inactivity={"first_reminder_days": 8, "second_reminder_days": 5, "maintainer_notify_days": 10})
        with self.assertRaises(ConfigError):
            _make_cfg(max_active_assignments=0)

    def test_cli_dry_run_mode_reads_event_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            event_path = Path(tmp) / "event.json"
            cfg_path.write_text(json.dumps({
                "repo_name": "Raizeo/RelayGrid",
                "default_branch": "main",
                "contributing_url": "https://example.com/CONTRIBUTING.md",
                "code_of_conduct_url": "https://example.com/CODE_OF_CONDUCT.md",
            }))
            event_path.write_text(json.dumps({"action": "created", "issue": {"number": 1}, "comment": {"id": 1, "user": {"login": "alice", "type": "User"}, "body": "just chatting"}}))
            code = cli_main(["--config", str(cfg_path), "--mode", "issue_comment", "--event-path", str(event_path), "--dry-run"])
            self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
