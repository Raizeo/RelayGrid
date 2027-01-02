# Contributor Bot Commands & Interaction Flows

## Contributor Commands

| Command | Description | Notes |
|---|---|---|
| `/claim` | Request assignment to the current issue. | Also triggered by polite natural phrases such as *"I'd like to work on this issue"* or *"I would like to take this up"*. Ignored inside code blocks, blockquotes, or negated sentences. |
| `/unclaim` | Release your own assignment on the current issue. | Only succeeds if you are currently assigned. |
| `/status` | Show assignee, claiming eligibility, `SWoC27` / difficulty labels, and your active assignment count. | Read-only check; never modifies state. |
| `/help` | Post the command summary and link to `CONTRIBUTING.md`. | Available to anyone. |

## How Contributors Discover the Bot

When an eligible, unassigned issue is opened or reopened, the bot posts a one-time comment explaining that contributors can self-assign by commenting `/claim`. It also points them to `/help`, `/status`, and `/unclaim`. The issue stays unassigned until a contributor explicitly claims it and the bot confirms the assignment. Already-assigned and excluded issues are not given this prompt.

For older open issues created before this feature existed, maintainers can run the idempotent **`backfill_claim_guides`** operation manually from **Actions → Contributor Bot → Run workflow** (with `dry_run` preview enabled by default). It uses the exact same eligibility rules, message body, and `event=claim_guide` marker, skips pull requests/closed/assigned/ineligible/already-guided issues, is safe to run repeatedly, and never assigns contributors. See [`BOT_SETUP.md`](BOT_SETUP.md#one-time-backfill-for-existing-open-issues) for step-by-step instructions.

## Maintainer Commands

Authorized maintainers only (verified via repository permissions / `author_association` / `maintainers` config—never by comment text):

| Command | Description |
|---|---|
| `/release @username` | Remove `@username` from the current issue and clear optional stale/in-progress labels. |
| `/override-assign @username` | Assign `@username` to the current open issue, bypassing the active assignment limit. |
| `/assignment-limit <1-20>` | Update the active assignment limit (persisted to `limit_state_issue_number` marker and, if token permits, repository variable `CONTRIBUTOR_BOT_MAX_ASSIGNMENTS`). |

## Eligibility & SWoC 2027 Behavior

- Recognizes the exact **`SWoC27`** label and repository-specific difficulty labels (`Easy`/`Medium`/`hard`/`advanced` in RelayGrid; `easy`/`medium`/`hard` in AccordRail).
- **Non-SWoC contributors are welcome** and are not rejected.
- Closed issues, pull requests, and issues carrying excluded labels (`duplicate`, `invalid`, `wontfix`, `question`) cannot be auto-claimed.
- Default limit: **3 active assignments per contributor per repository** (configurable).

## Example Interaction Flows

### 1. First-time contributor claiming a `SWoC27` issue

> **@new-dev:** I'd like to work on this issue.
>
> **@github-actions[bot]:** *(welcome comment, posted once ever for `@new-dev`)*
> Welcome to **Raizeo/RelayGrid**, @new-dev! Thanks for jumping in. Read `CONTRIBUTING.md`, branch from `feat/durable-delivery`, keep up to 3 active assignments, and share your plan before major changes.
>
> **@github-actions[bot]:**
> Assigned #203 to @new-dev! (`SWoC27`) · Difficulty: `Medium`
> - Share a brief plan before major design changes.
> - Open a PR referencing `Closes #203`.
> - Run `/unclaim` if you need to step back.

### 2. Assignment limit reached

> **@alice:** `/claim`
>
> **@github-actions[bot]:**
> @alice you already have **3** active assigned issues, which meets the limit of **3** in `Raizeo/RelayGrid`:
> - #204 — ...
> - #206 — ...
> - #209 — ...
> Please finish or `/unclaim` one before claiming #210. A maintainer can run `/override-assign @alice` if an exception is needed.

### 3. Simultaneous claims (race protection)

1. Both `@alice` and `@bob` comment `/claim` seconds apart.
2. GitHub Actions queues both jobs FIFO via `concurrency: cancel-in-progress: false`.
3. `@alice` passes checks, is assigned, and passes read-after-write verification.
4. `@bob`'s job re-fetches live issue state, sees `@alice` already assigned, and posts a polite notice without overwriting `@alice`.
5. Even if two runs overlapped past pre-write checks, post-write verification rolls back the later claimant deterministically by earliest valid claim comment ID.

### 4. PR tracking

- Opening PR #250 with `Closes #203` posts (and later updates in place) a tracking comment on #203.
- If PR author differs from assignee, the bot flags it gently for maintainer coordination without unassigning anyone.
- Closing a PR without merging **keeps the assignment** unchanged.
- Merging a PR updates the tracking comment and removes optional `in-progress`/`pr-open`/`stale` labels.

### 5. Inactivity reminders (no auto-release by default)

- **Day 5** without substantive assignee comment or linked PR activity → polite first check-in.
- **Day 8** → second check-in offering help or `/unclaim`.
- **Day 10** → pings maintainers so they can decide whether to run `/release @user`.
- Trivial comments like `+1`, `ping`, or `bump` do **not** reset the inactivity timer.
