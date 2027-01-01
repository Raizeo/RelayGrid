"""Strict slash-command and natural-language claim parser."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

CommandKind = Literal[
    "claim",
    "unclaim",
    "status",
    "help",
    "release",
    "override_assign",
    "assignment_limit",
    "invalid",
    "none",
]

GITHUB_USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_SLASH_LINE_RE = re.compile(r"^\s*(/[a-zA-Z][a-zA-Z0-9_-]*)(?:\s+(.*?))?\s*$")

# Conservative natural-language claim phrases — must NOT match questions or negations.
_NATURAL_CLAIM_PATTERNS = (
    re.compile(r"\bi(?:'d|\s+would)\s+like\s+to\s+(?:work\s+on|take\s+(?:this|it)(?:\s+up|\s+on)?|pick\s+(?:this|it)\s+up)\b", re.I),
    re.compile(r"\bi\s+(?:want|plan|wish)\s+to\s+work\s+on\s+this(?:\s+issue)?\b", re.I),
    re.compile(r"\bcan\s+i\s+(?:work\s+on|take(?:\s+up|\s+on)?|pick\s+up|be\s+assigned\s+to)\s+this(?:\s+issue)?\b", re.I),
    re.compile(r"\bmay\s+i\s+(?:work\s+on|take(?:\s+up|\s+on)?|be\s+assigned\s+to)\s+this(?:\s+issue)?\b", re.I),
    re.compile(r"\bplease\s+assign\s+(?:this(?:\s+issue)?\s+to\s+me|me(?:\s+to\s+this(?:\s+issue)?)?)\b", re.I),
    re.compile(r"\bcount\s+me\s+in\s+(?:for|on)\s+this(?:\s+issue)?\b", re.I),
    re.compile(r"\bi(?:'m|\s+am)\s+interested\s+in\s+working\s+on\s+this(?:\s+issue)?\b", re.I),
)

_NEGATION_RE = re.compile(
    r"\b(?:don't|do\s+not|cannot|can't|won't|no\s+longer|not\s+interested|unassign|drop|release|wait)\b",
    re.I,
)

# Code fences are stripped so examples pasted inside markdown blocks never fire commands.
_CODE_FENCE_RE = re.compile(r"```.*?```", re.S)
_BLOCKQUOTE_LINE_RE = re.compile(r"^\s*>.*$", re.M)

_ISSUE_REF_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|ref(?:erence[sd]?)?|part\s+of|related\s+to)\s*:?\s*(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#(\d+)\b",
    re.I,
)
_BARE_CLOSING_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*#(\d+)\b",
    re.I,
)


@dataclass(frozen=True)
class ParsedCommand:
    kind: CommandKind
    raw: str = ""
    target_user: str | None = None
    limit: int | None = None
    error: str | None = None
    source: Literal["slash", "natural", "none"] = "none"


def strip_non_command_markdown(body: str) -> str:
    """Remove fenced code blocks and quoted lines before parsing commands."""
    cleaned = _CODE_FENCE_RE.sub("", body or "")
    cleaned = _BLOCKQUOTE_LINE_RE.sub("", cleaned)
    return cleaned


def _parse_username(arg: str) -> tuple[str | None, str | None]:
    tokens = arg.strip().split()
    if len(tokens) != 1:
        return None, "Expected exactly one `@username` argument."
    candidate = tokens[0].lstrip("@")
    if not GITHUB_USERNAME_RE.fullmatch(candidate):
        return None, f"Invalid GitHub username `{tokens[0]}`."
    return candidate, None


def parse_command(body: str, *, allow_natural_language: bool = True) -> ParsedCommand:
    """Parse the first valid slash command or natural-language claim from a comment."""
    cleaned = strip_non_command_markdown(body)
    for line in cleaned.splitlines():
        match = _SLASH_LINE_RE.match(line)
        if not match:
            continue
        cmd = match.group(1).lower()
        arg = (match.group(2) or "").strip()

        if cmd == "/claim":
            if arg:
                return ParsedCommand(kind="invalid", raw=line.strip(), error="`/claim` takes no arguments.", source="slash")
            return ParsedCommand(kind="claim", raw=line.strip(), source="slash")
        if cmd == "/unclaim":
            if arg:
                return ParsedCommand(kind="invalid", raw=line.strip(), error="`/unclaim` takes no arguments.", source="slash")
            return ParsedCommand(kind="unclaim", raw=line.strip(), source="slash")
        if cmd == "/status":
            if arg:
                return ParsedCommand(kind="invalid", raw=line.strip(), error="`/status` takes no arguments.", source="slash")
            return ParsedCommand(kind="status", raw=line.strip(), source="slash")
        if cmd == "/help":
            if arg:
                return ParsedCommand(kind="invalid", raw=line.strip(), error="`/help` takes no arguments.", source="slash")
            return ParsedCommand(kind="help", raw=line.strip(), source="slash")
        if cmd == "/release":
            user, err = _parse_username(arg)
            if err:
                return ParsedCommand(kind="invalid", raw=line.strip(), error=f"Usage: `/release @username` ({err})", source="slash")
            return ParsedCommand(kind="release", raw=line.strip(), target_user=user, source="slash")
        if cmd == "/override-assign":
            user, err = _parse_username(arg)
            if err:
                return ParsedCommand(kind="invalid", raw=line.strip(), error=f"Usage: `/override-assign @username` ({err})", source="slash")
            return ParsedCommand(kind="override_assign", raw=line.strip(), target_user=user, source="slash")
        if cmd == "/assignment-limit":
            if not re.fullmatch(r"\d{1,2}", arg):
                return ParsedCommand(
                    kind="invalid",
                    raw=line.strip(),
                    error="Usage: `/assignment-limit <1-20>`.",
                    source="slash",
                )
            value = int(arg)
            if not (1 <= value <= 20):
                return ParsedCommand(
                    kind="invalid",
                    raw=line.strip(),
                    error="Assignment limit must be an integer between 1 and 20.",
                    source="slash",
                )
            return ParsedCommand(kind="assignment_limit", raw=line.strip(), limit=value, source="slash")

        # Unknown slash command in this repo — surface politely only for bot-like commands.
        if cmd in {"/assign", "/unassign", "/limit", "/override", "/take", "/drop"}:
            return ParsedCommand(
                kind="invalid",
                raw=line.strip(),
                error=f"Unknown command `{cmd}`. Run `/help` for supported commands.",
                source="slash",
            )

    if allow_natural_language and not _NEGATION_RE.search(cleaned):
        for pattern in _NATURAL_CLAIM_PATTERNS:
            if pattern.search(cleaned):
                return ParsedCommand(kind="claim", raw=cleaned.strip()[:200], source="natural")

    return ParsedCommand(kind="none")


def extract_linked_issues(title: str, body: str | None) -> list[int]:
    """Extract unique referenced issue numbers from a PR title and body."""
    text = f"{title or ''}\n{strip_non_command_markdown(body or '')}"
    seen: dict[int, None] = {}
    for match in _ISSUE_REF_RE.finditer(text):
        seen[int(match.group(1))] = None
    for match in _BARE_CLOSING_RE.finditer(text):
        seen[int(match.group(1))] = None
    return list(seen)
