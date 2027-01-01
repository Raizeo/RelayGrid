"""In-memory stateful double for GitHubClient supporting race and failure simulation."""

from __future__ import annotations

import copy
from typing import Any


class FakeGitHubClient:
    def __init__(self, repo: str = "Raizeo/RelayGrid", *, dry_run: bool = False) -> None:
        self.repo = repo
        self.dry_run = dry_run
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.events: dict[int, list[dict[str, Any]]] = {}
        self.pull_requests: dict[int, dict[str, Any]] = {}
        self.permissions: dict[str, str] = {}
        self.prior_users: set[str] = set()
        self.variables: dict[str, str] = {}
        self.mutations: list[tuple[str, Any]] = []
        self._next_comment_id = 1000
        self.allow_variable_writes = True

        # Optional race-injection hook executed just before add_assignees commits.
        self.before_assign_hook = None
        # Optional post-assign hook simulating another worker sneaking in before read-after-write.
        self.after_assign_hook = None

    def seed_issue(
        self,
        number: int,
        *,
        title: str = "Sample issue",
        state: str = "open",
        labels: list[str] | None = None,
        assignees: list[str] | None = None,
        created_at: str = "2027-01-01T00:00:00Z",
        state_reason: str | None = None,
    ) -> dict[str, Any]:
        issue = {
            "number": number,
            "title": title,
            "state": state,
            "state_reason": state_reason,
            "labels": [{"name": lbl} for lbl in (labels or [])],
            "assignees": [{"login": u} for u in (assignees or [])],
            "created_at": created_at,
        }
        self.issues[number] = issue
        self.comments.setdefault(number, [])
        self.events.setdefault(number, [])
        return issue

    def seed_comment(
        self,
        issue_number: int,
        user: str,
        body: str,
        *,
        comment_id: int | None = None,
        created_at: str = "2027-01-01T01:00:00Z",
        author_association: str = "NONE",
    ) -> dict[str, Any]:
        cid = comment_id if comment_id is not None else self._next_comment_id
        if comment_id is None:
            self._next_comment_id += 1
        comment = {
            "id": cid,
            "user": {"login": user, "type": "User"},
            "body": body,
            "created_at": created_at,
            "updated_at": created_at,
            "author_association": author_association,
        }
        self.comments.setdefault(issue_number, []).append(comment)
        return comment

    def seed_pr(
        self,
        number: int,
        author: str,
        title: str,
        body: str,
        *,
        state: str = "open",
        merged: bool = False,
        draft: bool = False,
        updated_at: str = "2027-01-05T00:00:00Z",
    ) -> dict[str, Any]:
        pr = {
            "number": number,
            "user": {"login": author, "type": "User"},
            "title": title,
            "body": body,
            "state": state,
            "merged": merged,
            "merged_at": updated_at if merged else None,
            "draft": draft,
            "created_at": updated_at,
            "updated_at": updated_at,
        }
        self.pull_requests[number] = pr
        return pr

    def get_issue(self, issue_number: int) -> dict[str, Any] | None:
        item = self.issues.get(issue_number)
        return copy.deepcopy(item) if item is not None else None

    def list_issues(self, *, state: str = "open", assignee: str | None = None, max_pages: int = 20) -> list[dict[str, Any]]:
        out = []
        for issue in self.issues.values():
            if state != "all" and issue.get("state") != state:
                continue
            if assignee:
                assigned = {u["login"].lower() for u in issue.get("assignees", [])}
                if assignee.lower() not in assigned:
                    continue
            out.append(copy.deepcopy(issue))
        return out

    def list_issue_comments(self, issue_number: int) -> list[dict[str, Any]]:
        return copy.deepcopy(self.comments.get(issue_number, []))

    def create_comment(self, issue_number: int, body: str) -> dict[str, Any]:
        self.mutations.append(("create_comment", (issue_number, body)))
        if self.dry_run:
            return {"dry_run": True}
        cid = self._next_comment_id
        self._next_comment_id += 1
        comment = {
            "id": cid,
            "user": {"login": "github-actions[bot]", "type": "Bot"},
            "body": body,
            "created_at": "2027-01-01T12:00:00Z",
            "updated_at": "2027-01-01T12:00:00Z",
        }
        self.comments.setdefault(issue_number, []).append(comment)
        return copy.deepcopy(comment)

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        self.mutations.append(("update_comment", (comment_id, body)))
        if self.dry_run:
            return {"dry_run": True}
        for thread in self.comments.values():
            for comment in thread:
                if comment["id"] == comment_id:
                    comment["body"] = body
                    return copy.deepcopy(comment)
        raise KeyError(comment_id)

    def add_assignees(self, issue_number: int, assignees: list[str]) -> dict[str, Any]:
        if self.before_assign_hook is not None:
            hook = self.before_assign_hook
            self.before_assign_hook = None
            hook(self, issue_number, assignees)
        self.mutations.append(("add_assignees", (issue_number, list(assignees))))
        if self.dry_run:
            return {"dry_run": True}
        issue = self.issues[issue_number]
        existing = {u["login"].lower() for u in issue["assignees"]}
        for login in assignees:
            if login.lower() not in existing:
                issue["assignees"].append({"login": login})
                existing.add(login.lower())
        if self.after_assign_hook is not None:
            hook = self.after_assign_hook
            self.after_assign_hook = None
            hook(self, issue_number, assignees)
        return copy.deepcopy(issue)

    def remove_assignees(self, issue_number: int, assignees: list[str]) -> dict[str, Any]:
        self.mutations.append(("remove_assignees", (issue_number, list(assignees))))
        if self.dry_run:
            return {"dry_run": True}
        to_remove = {u.lower() for u in assignees}
        issue = self.issues[issue_number]
        issue["assignees"] = [u for u in issue["assignees"] if u["login"].lower() not in to_remove]
        return copy.deepcopy(issue)

    def add_labels(self, issue_number: int, labels: list[str]) -> list[dict[str, Any]]:
        self.mutations.append(("add_labels", (issue_number, list(labels))))
        if self.dry_run:
            return []
        issue = self.issues[issue_number]
        existing = {lbl["name"].lower() for lbl in issue["labels"]}
        for lbl in labels:
            if lbl.lower() not in existing:
                issue["labels"].append({"name": lbl})
                existing.add(lbl.lower())
        return copy.deepcopy(issue["labels"])

    def remove_label(self, issue_number: int, label: str) -> None:
        self.mutations.append(("remove_label", (issue_number, label)))
        if self.dry_run:
            return
        issue = self.issues[issue_number]
        issue["labels"] = [lbl for lbl in issue["labels"] if lbl["name"].lower() != label.lower()]

    def list_pull_requests(self, *, state: str = "all", max_pages: int = 10) -> list[dict[str, Any]]:
        out = []
        for pr in self.pull_requests.values():
            if state != "all" and pr.get("state") != state:
                continue
            out.append(copy.deepcopy(pr))
        return out

    def list_issue_events(self, issue_number: int) -> list[dict[str, Any]]:
        return copy.deepcopy(self.events.get(issue_number, []))

    def get_collaborator_permission(self, username: str) -> str | None:
        return self.permissions.get(username.lower())

    def user_has_prior_interaction(self, username: str, *, current_issue_number: int) -> bool:
        return username.lower() in {u.lower() for u in self.prior_users}

    def set_repo_variable(self, name: str, value: str) -> bool:
        self.mutations.append(("set_repo_variable", (name, value)))
        if not self.allow_variable_writes:
            return False
        if not self.dry_run:
            self.variables[name] = value
        return True
