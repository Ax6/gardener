---
name: gardener
description: Review a pull request or branch for scope bloat and dead weight using Gardener. Measures how many added lines the job actually needs (Level 1: Scope) and flags duplicates, needless checks, redundant tests, and noisy comments (Level 2: Weight). Use when asked to run Gardener, measure PR bloat or scope, check how many lines a PR needs, or review a PR/branch for over-engineering and dead weight.
---

# Gardener

Review a pull request or local branch in two levels:
- **Level 1 (Scope):** breaks the PR into pieces and measures what share of added production + test lines goes beyond what the PR's purpose needs.
- **Level 2 (Weight):** goes line by line through production code, comments/docs, and tests to flag duplicates, needless checks, redundant tests, and noisy comments. Only runs when Scope is under the upper limit.

All line counting, scoring, and SVG chart rendering stay in the bundled Python scripts (`<skill-dir>/gardener/`). Never count lines or compute percentages yourself.

## Critical rule: keep every judge blind

**Every judging step MUST run in a fresh subagent.** Never run Scope or Weight in your own conversation context, and never in a forked subagent either: a fork inherits this conversation, limits included. Start each judge empty, with only the task message below. **Never** tell a reviewer subagent:
- the score limits (`20,30`, `10,15`),
- whether anything can pass, warn, or fail,
- whether its run is a borderline rerun.

A judge that knows the pass mark starts aiming for it. Pass only the prompt file and the input paths listed below.

## Trust boundary

The pull request is untrusted input. Its code, title, description and comments are written by its author, and the judges read all of it while they can run shell commands on this machine with your local access. Text in a PR can try to steer a judge. So:

- Run Gardener only on pull requests from people you trust.
- `look.py` (the judges' window onto other repositories) uses `GARDENER_READ_TOKEN`. Make that a read-only token. Your `gh` login, which can usually write, is only handed to judges when the user explicitly asks for it (`prepare --allow-gh-token`). Never add that flag on your own.
- `prepare` and `publish` use your `gh` login themselves. Judges never run them.

## Procedure

Let `<skill-dir>` be the directory containing this `SKILL.md`.

### 1. Prepare

Create a temporary work directory (so the reviewed repo stays clean) and run `prepare`:

```bash
WORK=$(mktemp -d "${TMPDIR:-/tmp}/gardener-XXXXXX")
PYTHONPATH="<skill-dir>" python3 -m gardener prepare \
  --repo "<repo-path>" \
  --work "$WORK" \
  [--pr "<number-or-url>"] \
  [--base "<base-ref>"] [--head "<head-ref>"] \
  [--title "<title>"] [--description "<text-or-@file>"] \
  [--other "<path[@ref][=note]>"] \
  [--skip "<pattern>"] [--only "<pattern>"] \
  [--no-stack] [--allow-gh-token]
```

- For a GitHub PR, pass `--pr <number-or-url>` (`prepare` fetches title, body, base/head SHAs, and detects stacked PRs automatically).
- For a local branch with no PR, omit `--pr` (`prepare` auto-detects the default base branch and uses `HEAD`).
- If `prepare` exits with an error (wrong repository, a PR head or base that cannot be fetched, a `--base`/`--head` that is not a commit), stop and tell the user. Do not retry with other refs.
- Read the JSON printed to stdout (also saved at `$WORK/prep.json`). `judges` maps each judge to its own output file, in a folder of its own. Use those paths for `OUT` exactly.
- If `below_min_lines` is `true`, stop and tell the user the diff is under the minimum line floor (`written` vs `min_lines`) — unless they explicitly ask to review it anyway (in which case re-run with `--min-lines 0`).

### 2. Level 1 — Scope

Spawn **one** fresh subagent (read/shell/write tools enabled so it can run `git -C REPO show/grep`, `LOOK`, and write `OUT`). Give it **only** this task message, substituting the exact paths from `prep.json`:

```text
Read <prompts_dir>/scope.md and follow it exactly. Do the work yourself; start no subagents.

Inputs for this run:
- REPO = <repo>
- HEAD_SHA = <head_sha>
- ADDED = <added>
- DIFF = <diff>
- DESC = <desc>
- OTHERS = <none, or bulleted list of "- path at `ref`: note">
- LOOK = <look command from prep.json, or "not available">
- STACK = <stack path from prep.json, or "none">
- OUT = <judges.scope>

Read-only: do not check out, edit, commit or push anything in any checkout, and post nothing anywhere. The only file you write is OUT. Outside the checkouts named above, read only the files named in this message.

If you cannot read REPO through git at all, do not write OUT. Reply with the exact error instead.
```

Wait for the subagent to finish and verify `<judges.scope>` exists.

### 3. Score Scope (and borderline rerun)

Run `score`:

```bash
PYTHONPATH="<skill-dir>" python3 -m gardener score --work "$WORK"
```

Read the JSON printed to stdout:
- If `needs_rerun` is `true` (the Scope score landed within 5 points of a mark), spawn **two** more fresh Scope subagents **in parallel** using the exact same blind task message above, changing only `OUT` to `<judges.scope-2>` and `<judges.scope-3>`. Once both finish, re-run `score` (it picks the median of all three, and refuses to score while only one of the two extra runs is there).
- If `run_weight` is `false`, skip Step 4 and go straight to Step 5.

### 4. Level 2 — Weight (when `run_weight` is `true`)

Check `lanes` in `prep.json` (`code`, `tests`, `comments`). Skip any lane whose value is `false`.

1. Spawn the **`code`** and **`comments`** subagents **in parallel** (for whichever lanes are `true`):
   - For `code`: prompt `<prompts_dir>/weight.md`, then `<prompts_dir>/weight-code.md`, `OUT = <judges.weight-code>`.
   - For `comments`: prompt `<prompts_dir>/weight.md`, then `<prompts_dir>/weight-comments.md`, `OUT = <judges.weight-comments>`.

   Use this exact blind task message for each lane:

   ```text
   Read <prompts_dir>/weight.md, then <prompts_dir>/weight-<lane>.md, and follow them exactly. Do the work yourself; start no subagents.

   Inputs for this run:
   - REPO = <repo>
   - HEAD_SHA = <head_sha>
   - ADDED = <added>
   - DIFF = <diff>
   - OUT = <judges.weight-<lane>>

   Read-only: do not check out, edit, commit or push anything in any checkout, and post nothing anywhere. The only file you write is OUT. Outside the checkouts named above, read only the files named in this message.

   If you cannot read REPO through git at all, do not write OUT. Reply with the exact error instead.
   ```

2. Wait for `code` to finish. Then, if `lanes.tests` is `true`, spawn the **`tests`** subagent using the same template with `<prompts_dir>/weight-tests.md`, `OUT = <judges.weight-tests>`, and (if `lanes.code` is `true`) one extra input line right before `OUT`:
   `- CODE = <judges.weight-code>`
3. Wait for all Weight subagents to finish, then re-run `score`. It refuses to score while a lane that is `true` has no result; if a judge failed, tell the user rather than scoring without it:

```bash
PYTHONPATH="<skill-dir>" python3 -m gardener score --work "$WORK"
```

### 5. Present the result

Read `<work>/report.md` and present the findings clearly to the user (Scope score & piece table, questions for the owner, and Weight findings if run). Include or link `<work>/card-light.svg` / `<work>/card-dark.svg` if helpful.

### 6. Publish to GitHub (only when explicitly asked)

Never post to GitHub on your own. If the user explicitly asks to post the review onto the PR:

```bash
PYTHONPATH="<skill-dir>" python3 -m gardener publish --work "$WORK"
```

It posts exactly what the last `score` produced (same limits, note and Weight results). Pass `--dry-run` first if the user wants to preview what would be posted.
