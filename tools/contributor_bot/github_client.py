"""Rate-limit-aware, retry-safe GitHub REST API client using Python stdlib only."""

from __future__ import annotations

import json
import logging
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("contributor_bot.github")


class GitHubAPIError(RuntimeError):
    """Raised when a GitHub API request fails after bounded retries."""

    def __init__(self, status: int, message: str, *, method: str = "", path: str = "") -> None:
        self.status = status
        self.method = method
        self.path = path
        super().__init__(f"GitHub API {method} {path} failed with HTTP {status}: {message}")


class RateLimitError(GitHubAPIError):
    """Raised when GitHub rate limits are exhausted beyond the retry budget."""


@dataclass
class RetryConfig:
    max_retries: int = 3
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 30.0
    max_rate_limit_wait_seconds: float = 60.0
    timeout_seconds: float = 20.0


def _sanitize_error_message(raw: bytes) -> str:
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
        msg = str(data.get("message") or "").strip()
    except Exception:
        msg = raw.decode("utf-8", errors="replace").strip()
    return msg[:300] or "unknown error"


class GitHubClient:
    """Thin REST v3 client supporting dry-run mode, pagination, and safe retries."""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        api_base: str = "https://api.github.com",
        dry_run: bool = False,
        retry: RetryConfig | None = None,
        sleep_fn=time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        if "/" not in repo:
            raise ValueError("repo must be in 'owner/name' format")
        self.repo = repo
        self._token = token
        self.api_base = api_base.rstrip("/")
        self.dry_run = dry_run
        self.retry = retry or RetryConfig()
        self._sleep = sleep_fn
        self._rng = rng or random.Random()

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "relaygrid-accordrail-contributor-bot/1.0",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> tuple[Any, dict[str, str]]:
        if self.dry_run and method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            logger.info("dry_run_mutation", extra={"method": method, "path": path, "payload": payload})
            return {"dry_run": True, "method": method, "path": path, "payload": payload}, {}

        url = f"{self.api_base}{path}"
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            if query:
                url = f"{url}?{query}"

        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = self._headers()
        if body is not None:
            headers["Content-Type"] = "application/json"

        last_exc: GitHubAPIError | None = None
        for attempt in range(self.retry.max_retries + 1):
            req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
            try:
                with urllib.request.urlopen(req, timeout=self.retry.timeout_seconds) as resp:
                    raw = resp.read()
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    if not raw:
                        return None, resp_headers
                    return json.loads(raw.decode("utf-8")), resp_headers
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
                message = _sanitize_error_message(raw)

                if allow_404 and exc.code == 404:
                    return None, resp_headers

                retryable_status = exc.code in {408, 429, 500, 502, 503, 504}
                is_secondary_rate_limit = exc.code == 403 and (
                    resp_headers.get("x-ratelimit-remaining") == "0"
                    or "rate limit" in message.lower()
                )
                if not retryable_status and not is_secondary_rate_limit:
                    raise GitHubAPIError(exc.code, message, method=method, path=path) from exc

                wait = self._compute_wait(attempt, resp_headers, is_rate_limit=is_secondary_rate_limit or exc.code == 429)
                if (is_secondary_rate_limit or exc.code == 429) and wait > self.retry.max_rate_limit_wait_seconds:
                    raise RateLimitError(exc.code, message, method=method, path=path) from exc

                last_exc = (
                    RateLimitError(exc.code, message, method=method, path=path)
                    if (is_secondary_rate_limit or exc.code == 429)
                    else GitHubAPIError(exc.code, message, method=method, path=path)
                )
                if attempt >= self.retry.max_retries:
                    raise last_exc from exc
                logger.warning(
                    "github_api_retry",
                    extra={"method": method, "path": path, "status": exc.code, "attempt": attempt + 1, "wait_seconds": round(wait, 2)},
                )
                self._sleep(wait)
            except (urllib.error.URLError, TimeoutError) as exc:
                last_exc = GitHubAPIError(0, type(exc).__name__, method=method, path=path)
                if attempt >= self.retry.max_retries:
                    raise last_exc from exc
                wait = self._compute_wait(attempt, {}, is_rate_limit=False)
                self._sleep(wait)

        assert last_exc is not None
        raise last_exc

    def _compute_wait(self, attempt: int, headers: dict[str, str], *, is_rate_limit: bool) -> float:
        retry_after = headers.get("retry-after")
        if retry_after and retry_after.strip().isdigit():
            return max(0.0, float(retry_after.strip()))
        if is_rate_limit and headers.get("x-ratelimit-reset", "").strip().isdigit():
            reset_at = int(headers["x-ratelimit-reset"].strip())
            delta = reset_at - time.time()
            if delta > 0:
                return delta
        upper = min(self.retry.max_delay_seconds, self.retry.base_delay_seconds * (2 ** attempt))
        return self._rng.uniform(upper * 0.5, upper)

    def _paginate(self, path: str, *, params: dict[str, Any] | None = None, max_pages: int = 20) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        base_params = dict(params or {})
        base_params.setdefault("per_page", 100)
        for page in range(1, max_pages + 1):
            base_params["page"] = page
            data, _headers = self._request("GET", path, params=base_params)
            if not isinstance(data, list) or not data:
                break
            results.extend(data)
            if len(data) < int(base_params["per_page"]):
                break
        return results

    # --- High-level repository operations ---

    def get_issue(self, issue_number: int) -> dict[str, Any] | None:
        return self._request("GET", f"/repos/{self.repo}/issues/{issue_number}", allow_404=True)[0]

    def list_issues(self, *, state: str = "open", assignee: str | None = None, max_pages: int = 20) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"state": state}
        if assignee:
            params["assignee"] = assignee
        items = self._paginate(f"/repos/{self.repo}/issues", params=params, max_pages=max_pages)
        # Exclude pull requests (GitHub's /issues endpoint returns both).
        return [item for item in items if "pull_request" not in item]

    def list_issue_comments(self, issue_number: int) -> list[dict[str, Any]]:
        return self._paginate(f"/repos/{self.repo}/issues/{issue_number}/comments")

    def create_comment(self, issue_number: int, body: str) -> dict[str, Any]:
        return self._request("POST", f"/repos/{self.repo}/issues/{issue_number}/comments", payload={"body": body})[0]

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        return self._request("PATCH", f"/repos/{self.repo}/issues/comments/{comment_id}", payload={"body": body})[0]

    def add_assignees(self, issue_number: int, assignees: list[str]) -> dict[str, Any]:
        return self._request("POST", f"/repos/{self.repo}/issues/{issue_number}/assignees", payload={"assignees": assignees})[0]

    def remove_assignees(self, issue_number: int, assignees: list[str]) -> dict[str, Any]:
        return self._request("DELETE", f"/repos/{self.repo}/issues/{issue_number}/assignees", payload={"assignees": assignees})[0]

    def add_labels(self, issue_number: int, labels: list[str]) -> list[dict[str, Any]]:
        return self._request("POST", f"/repos/{self.repo}/issues/{issue_number}/labels", payload={"labels": labels})[0] or []

    def remove_label(self, issue_number: int, label: str) -> None:
        encoded = urllib.parse.quote(label, safe="")
        self._request("DELETE", f"/repos/{self.repo}/issues/{issue_number}/labels/{encoded}", allow_404=True)

    def get_pull_request(self, pr_number: int) -> dict[str, Any] | None:
        return self._request("GET", f"/repos/{self.repo}/pulls/{pr_number}", allow_404=True)[0]

    def list_pull_requests(self, *, state: str = "all", max_pages: int = 10) -> list[dict[str, Any]]:
        return self._paginate(f"/repos/{self.repo}/pulls", params={"state": state}, max_pages=max_pages)

    def list_issue_events(self, issue_number: int) -> list[dict[str, Any]]:
        return self._paginate(f"/repos/{self.repo}/issues/{issue_number}/events", max_pages=5)

    def get_collaborator_permission(self, username: str) -> str | None:
        encoded = urllib.parse.quote(username, safe="")
        data, _headers = self._request("GET", f"/repos/{self.repo}/collaborators/{encoded}/permission", allow_404=True)
        if not isinstance(data, dict):
            return None
        return data.get("permission")

    def user_has_prior_interaction(self, username: str, *, current_issue_number: int) -> bool:
        """Check whether a contributor has prior issues/PRs in this repo (best-effort)."""
        encoded_user = urllib.parse.quote(username, safe="")
        data, _headers = self._request(
            "GET",
            "/search/issues",
            params={"q": f"repo:{self.repo} involves:{encoded_user}", "per_page": 5},
        )
        if not isinstance(data, dict):
            return True  # fail closed against noisy repeat welcomes
        items = data.get("items") or []
        for item in items:
            if item.get("number") != current_issue_number:
                return True
        return False

    def set_repo_variable(self, name: str, value: str) -> bool:
        """Optional persistence for /assignment-limit; returns False if token lacks variable scope."""
        try:
            existing = self._request("GET", f"/repos/{self.repo}/actions/variables/{name}", allow_404=True)[0]
            if existing is None:
                self._request("POST", f"/repos/{self.repo}/actions/variables", payload={"name": name, "value": value})
            else:
                self._request("PATCH", f"/repos/{self.repo}/actions/variables/{name}", payload={"name": name, "value": value})
            return True
        except GitHubAPIError as exc:
            logger.warning("repo_variable_update_skipped", extra={"var_name": name, "status": exc.status})
            return False
