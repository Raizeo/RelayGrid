# Contributor Bot Setup & Operations (`BOT_SETUP.md`)

This guide covers installing, verifying, and safely enabling the zero-dependency Python Contributor Automation Bot for **RelayGrid** and **AccordRail**.

## Architecture

- **Implementation:** Pure Python 3.12 standard library (`tools/contributor_bot/`). Zero `pip` dependencies, sub-second startup, deterministic unit/integration tests.
- **Zero-DB durable state:** Idempotency, first-time welcome tracking, inactivity reminder stages, PR status updates, and limit overrides are stored in compact HTML comment markers (`<!-- contributor-bot:v1 ... -->`) on GitHub comments.
- **Security model:**
  - `issue_comment` and `pull_request_target` workflows check out **only** `github.event.repository.default_branch` with `persist-credentials: false`. Untrusted fork PR code is **never** checked out or executed.
  - Event text (`comment.body`, `pr.title`, `pr.body`) is read exclusively from `$GITHUB_EVENT_PATH` inside Python—never interpolated into shell commands.
  - Least-privilege `GITHUB_TOKEN` permissions (`contents: read`, `issues: write`, `pull-requests: read`).
  - Maintainer authorization checks `maintainers` allowlist, `author_association` (`OWNER`, `MEMBER`, `COLLABORATOR`), and GitHub collaborator permission API (`admin`, `maintain`, `write`).
- **Concurrency & race protection:**
  - Per-issue/per-PR `concurrency:` group with `cancel-in-progress: false` executes simultaneous claims FIFO.
  - Fresh `GET /issues/{n}` re-fetch immediately before `POST /assignees`.
  - Read-after-write verification deterministically keeps the earliest valid claimant and rolls back any concurrent loser.

## Existing Repository Audit Findings (Action Items for Maintainers)

### RelayGrid (`Raizeo/RelayGrid`)
- Live GitHub default branch is confirmed as **`feat/durable-delivery`** (matching `.github/contributor-bot.json` and `CONTRIBUTING.md`).
- Optional status labels (`labels.awaiting_maintainer`, `labels.stale`, `labels.in_progress`, `labels.pr_open`) default to `""` so the bot never fails or silently creates unexpected labels. Create desired labels first if you want automated labeling.
- `dry_run` is set to **`false`** (live mode enabled per maintainer approval) in `.github/contributor-bot.json`. You can temporarily force dry-run mode at any time via repository variable `CONTRIBUTOR_BOT_DRY_RUN=true` or the `workflow_dispatch` checkbox.

## Repository Secrets & Variables

| Name | Kind | Required? | Purpose |
|---|---|---|---|
| `GITHUB_TOKEN` | Built-in Action token | **Yes** (automatic) | Used by all three workflows with explicit least-privilege `permissions:`. No manual secret creation needed. |
| `CONTRIBUTOR_BOT_DRY_RUN` | Repository variable | No (default `false`) | Set to `true` to temporarily force dry-run mode without editing JSON config. |
| `CONTRIBUTOR_BOT_MAX_ASSIGNMENTS` | Repository variable | No (default `3`) | Overrides `max_active_assignments` from `.github/contributor-bot.json` (1–20). |
| `CONTRIBUTOR_DASHBOARD_ENABLED` | Repository variable | No (default unset) | Set to `true` to enable weekly/manual GitHub Pages dashboard deployment. |

No custom secrets are required for standard operation. Only add a fine-grained PAT (`Variables: write`) if you want `/assignment-limit` to write `CONTRIBUTOR_BOT_MAX_ASSIGNMENTS` automatically instead of using `limit_state_issue_number`.

### AccordRail (`Raizeo/AccordRail`)
- Live GitHub label is **`SWoC27`**, while `CONTRIBUTING.md` and `README.md` currently mention `SWOC-2027`. Update those docs to match `SWoC27` when convenient.
- `CONTRIBUTING.md` currently states *"One active issue at a time"*. `.github/contributor-bot.json` defaults to `max_active_assignments: 3` per your bot specification—align `CONTRIBUTING.md` or set `max_active_assignments: 1` as preferred.
- AccordRail has no `.github/CODEOWNERS` yet; consider adding one (`* @Raizeo`).
- `dry_run` is set to **`false`** (live mode enabled per maintainer approval) in `.github/contributor-bot.json`.

## Step-by-Step Activation

1. **Review & commit locally** (both repositories keep the identical `tools/contributor_bot/` package and their own `.github/contributor-bot.json`):
   - `tools/contributor_bot/`
   - `.github/contributor-bot.json`
   - `.github/workflows/contributor-bot.yml`
   - `.github/workflows/contributor-inactivity.yml`
   - `.github/workflows/contributor-dashboard.yml` *(optional)*
   - `docs/contributor-bot/BOT_SETUP.md`
   - `docs/contributor-bot/COMMANDS.md`
2. **Run local tests (zero dependencies needed):**
   ```bash
   python3 -m unittest discover -s tools/contributor_bot/tests -v
   ```
3. **Verify live mode configuration (or optional dry-run check):**
   - Both repositories are configured with `"dry_run": false` (live mode).
   - To run a safe test before opening to traffic, trigger `Contributor Inactivity Reminders` via **Actions → Run workflow** with `dry_run: true`, or temporarily set repo variable `CONTRIBUTOR_BOT_DRY_RUN=true`.
   - Confirm **Settings → Actions → General → Workflow permissions** allows `GITHUB_TOKEN` read/write (or keep per-workflow `permissions:` enabled).
4. **Commit & push when ready:**
   - Once pushed to each repo's default branch (`feat/durable-delivery` for RelayGrid; `main` for AccordRail), GitHub activates `issue_comment`, `pull_request_target`, and scheduled workflows automatically.
5. **Optional — persistent `/assignment-limit` via repository variable:**
   - Standard `GITHUB_TOKEN` cannot write Actions repository variables (`actions/variables`). If you want `/assignment-limit N` to update `CONTRIBUTOR_BOT_MAX_ASSIGNMENTS` automatically, either:
     - Set `limit_state_issue_number` in `.github/contributor-bot.json` to a pinned maintainer-only tracking issue (zero extra tokens needed!), **or**
     - Provide a fine-grained PAT with `Variables: write` scoped strictly to that repository.
6. **Optional — GitHub Pages dashboard:**
   - Under **Settings → Pages**, set **Source** to **GitHub Actions**.
   - Set repository variable `CONTRIBUTOR_DASHBOARD_ENABLED=true`.
   - Trigger `Contributor Activity Dashboard` manually or wait for the weekly Monday cron.
   - Only aggregate public counts and alphabetical active contributor handles are published—no emails, no private metadata, no rankings.

## Sharing Between RelayGrid and AccordRail

The package is intentionally **self-contained in both repositories** so neither repo depends on cross-repo tokens or breaks when the other changes. To verify both copies stay identical:

```bash
diff -ru /path/to/RelayGrid/tools/contributor_bot /path/to/AccordRail/tools/contributor_bot
```

If you prefer a single source of truth later, wrap the CLI step in a `workflow_call` workflow in `Raizeo/RelayGrid` and call it from `Raizeo/AccordRail` while keeping each repo's `.github/contributor-bot.json` local.

## One-Time Backfill for Existing Open Issues

Issues opened before the automatic claim-guide handler was added can receive the exact same claim-guide comment via the manual `workflow_dispatch` operation in **Actions → Contributor Bot → Run workflow**:

1. Open the **Actions** tab and select **Contributor Bot**.
2. Click **Run workflow** on the default branch.
3. Keep `action` set to **`backfill_claim_guides`**.
4. Leave **`dry_run` checked (`true`)** first to preview which open issues would receive the comment, then re-run with **`dry_run` unchecked (`false`)** to post the comments.

**Included vs excluded:**
- **Included:** Open, unassigned issues that pass the repository's existing eligibility rules and do not already carry the `<!-- contributor-bot:v1 event=claim_guide -->` marker.
- **Excluded:** Pull requests, closed issues, already-assigned issues, ineligible issues (e.g., `duplicate`, `invalid`, `wontfix`, `question`), and issues that already received the claim guide.

**Safety guarantees:**
- **Idempotent:** Re-running the backfill never posts duplicate claim-guide comments.
- **Never assigns contributors:** Only posts the informational claim-guide comment.
- **Serialized:** Uses its own `concurrency:` group (`backfill-claim-guides`) with `cancel-in-progress: false`.
- **Rate-limit & error safe:** Per-issue non-rate-limit errors are logged and skipped so other issues proceed; rate-limit exhaustion stops cleanly and returns a non-zero status so re-running resumes safely.

## Troubleshooting

- **Bot ignores a comment:** Check that it is on an **issue** (not a PR), not posted by a bot, not inside a Markdown code block or blockquote, and contains a valid command or non-negated claim phrase.
- **Maintainer command rejected:** Confirm the user is in `maintainers`, has `author_association` in `OWNER`/`MEMBER`/`COLLABORATOR`, or has `admin`/`maintain`/`write` permission.
- **Rate-limit errors:** `github_client.py` automatically honors `Retry-After` and `X-RateLimit-Reset` up to `60s` with bounded exponential backoff + jitter.
