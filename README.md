<div align="center">

# 🪴 Gardener

### Oh no!! Bloat on your PR? Call the gardener ✂️

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="examples/first-push-dark.svg">
  <img alt="A Gardener review of a made-up pull request. Scope: 69% more than it needs, above the limit. Weight: not run." src="examples/first-push-light.svg" width="760">
</picture>

<sub>(A made-up PR, but you've met it: 572 lines written, 164 needed)</sub>

</div>

<br>

## Wait, what is this

You know the PR. Somebody had to add one endpoint and one column, and somehow it came out at a thousand lines. Bro. A thousand lines to save one thing in the database??

The annoying part is that you can't even complain properly, because every line is fine! It has tests! It "handles failures"! So you approve it, and now your repo owns a retry system for something that costs the user one extra click, plus a history table that nobody is ever going to read.

Gardener is an agent skill that reads a PR or branch, figures out what it's actually for, and counts how many of those lines the job needed. Then it draws a chart with the crap coloured pink (and can post it to the PR if you ask). Everybody gets the same treatment, including you (sorry).

## Two levels 🎮

**Level 1 is Scope ✂️** It chops the PR into pieces (a function, a table, a background job, plus whatever tests only exist for that piece) and asks about each one: does the thing this PR is for need it? And if it does, how much code would it take if you did it the way the repo already does this kind of stuff? Your score is how much of the PR goes beyond that.

**Level 2 is Weight 🌿** This one goes line by line, looking for the small stuff: code the repo already has somewhere else, checks that can never fire, a test that checks the same thing as the test right above it, comments like `// increment the counter` (thanks). Your score is how many of your added lines got flagged.

| | 🌱 Ok | ⚠️ Borderline | 🥀 Above the limit |
|---|---|---|---|
| ✂️ Scope: lines beyond what it needs | under 20% | 20 to 30% | over 30% |
| 🌿 Weight: added lines flagged | under 10% | 10 to 15% | over 15% |

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="examples/after-the-cut-dark.svg">
  <img alt="The same made-up pull request after the extra pieces were cut. Scope: 8%, Ok, down from 69%. Weight: 12%, Borderline." src="examples/after-the-cut-light.svg" width="760">
</picture>

<sub>Same PR, one haircut later. The chart updates in place and Level 2 is unlocked!</sub>
</div>

## What shows up on the PR

One review, written for someone who has never seen the code. Under the chart you get a table of where the extra lines are. This is the one for the chart at the top:

| Piece | Finding (has → needs) | Why |
|---|---|---|
| **Record every export attempt and retry failed ones** | Not needed<br>316 → 0 | This is what "guaranteed delivery" in the title asks for. One failed download costs the user one more click, the export is free, and no other download here retries. |
| **Keep a list of export formats** | Not needed<br>42 → 0 | The list has one entry, CSV. Nothing adds a second format, here or in the services that call this one. |
| **Check again that the month is closed** | Not needed<br>22 → 0 | The reports service already refuses an open month on the same request, and its own test shows it. |
| **Download a monthly report as CSV** | Oversized<br>126 → 112 | About a quarter of its code is its own CSV writer. The repo already has one, and the invoice download uses it. |
| **Limit the size of the file** | Unsure<br>14 → ? | No limit is written down anywhere. The size of the largest real report would settle it. |

Under the table there's a short list of questions for whoever owns the code ("is a second export format actually planned?"), because some of these calls aren't Gardener's to make. The Level 2 findings go as comments directly on the lines they're about.

## Ok I want it

Gardener is a native skill ([`SKILL.md`](SKILL.md) + zero-dependency Python scripts + `prompts/`). Your coding agent orchestrates the review using fresh subagents as blind judges, while Python handles diffing, line classification, scoring, SVG rendering, and optional GitHub posting.

**1.** Clone this repo and symlink it into your agent's skills directory (for example `~/.claude/skills/gardener`):

```bash
git clone https://github.com/Ax6/gardener
ln -s "$(pwd)/gardener" ~/.claude/skills/gardener
```

**2.** Ask your agent to run Gardener on a PR or branch:

- *"Run gardener on PR #728"*
- *"Check this branch with gardener"*
- *"Run gardener on https://github.com/org/repo/pull/42 and post the review when done"*

If you're signed into `gh` (`gh auth login`), Gardener fetches PR metadata and detects stacked PRs. To let the reviewer look up other repos and open PRs in your org (via `look.py`), set `GARDENER_READ_TOKEN` to a read-only token. It won't borrow your `gh` login for that unless you ask for it (`prepare --allow-gh-token`), because that login can usually write.

**3.** Go make a coffee ☕ Small PRs finish in a couple of minutes. Thousand-line ones take longer, since the reviewer really does go and read the code around every piece.

## How the skill runs under the hood

```bash
WORK=$(mktemp -d "${TMPDIR:-/tmp}/gardener-XXXXXX")
python3 -m gardener prepare --repo . --pr 42 --work "$WORK"
# -> coordinator spawns blind Scope subagent(s) -> judges/scope*/scope*.json
python3 -m gardener score --work "$WORK"
# -> if Scope passes, coordinator spawns blind Weight subagents -> judges/weight-*/weight-*.json
python3 -m gardener score --work "$WORK"
# -> writes report.md, card-light.svg, card-dark.svg, outcome.json
python3 -m gardener publish --work "$WORK"   # opt-in: posts exactly what score produced
```

```bash
python3 -m unittest discover tests   # the tests
python3 examples/demo.py             # redraw the example charts
```

## How the counting works

Models are great at judging code and terrible at adding numbers up, so the model never gets to add anything up. A script sorts every added line first (production, tests, docs, generated, config). The reviewer answers with line ranges and reasons, and it is never asked for a total. Then a script counts what's inside those ranges and draws the chart.

```
scope  = (lines it has − lines it needs) ÷ lines it has        production and test lines
weight = lines flagged ÷ lines added                           code, comments, tests and doc prose
```

<details>
<summary>The fine print</summary>

<br>

- Generated files, config and blank lines are never counted. Neither is a line that only changed its spacing, like the struct your formatter re-aligned.
- Experiments are yours to keep messy. Pass the folders with `--skip` (for example `--skip lab/`) and they're left out. The test for what belongs there: if you deleted the folder tomorrow, would anything that runs break?
- Tests count with the piece they belong to: cut the piece and its tests go too, keep it and they all stay. Whether a piece you keep has too many tests is Level 2's call.
- Doc files are left out of Scope. Weight looks at them.
- A piece the reviewer couldn't settle counts as needed and shows up as a question.
- When a Scope score lands within five points of a mark, the review runs two more times and the middle score counts.

</details>

## Rules the reviewer has to follow

The prompts are in [`prompts/`](prompts) and they're pretty much the whole product, so go read them. These do most of the work:

- It has no idea what its score decides. Nobody tells it the limits, or that anything can fail. A judge who knows the pass mark starts aiming for it.
- "Durable", "guaranteed", "hardened" and friends never count as what the PR is for. Those words are how a title asks for extra machinery, and the machinery has to earn its place: what does one failure cost, compared to the lines it adds?
- Some stuff is never bloat: the thing the PR is for and the test that shows it, the only check on input from outside, the only check on who can see or change data, error handling that stops stored data getting lost, and changes the PR forces in other places.
- It has to go and look before it rules. It can't call a line a duplicate until it has found the code being duplicated, and it writes down what it searched for.
- An open PR counts as existing. Half of a change often lives in another repo's PR that isn't merged yet, so with `GARDENER_READ_TOKEN` the reviewer checks open PRs before it says "nobody uses this". And when a field in a response has no reader anywhere, that's a question for you ("who is going to read this?") and not a cut.
- Simple words only.

## Where it's still dumb

- Scores wobble. Run the same review twice and the score can move by a few points, and on one big PR we saw 14. That's why Borderline exists, and why Scope runs two more times when a score lands close to a mark.
- Different models are differently strict. Same PR, same prompt: one model called about 50% of it extra, another about 85%. Both said "way over", but the marks only mean something for the model you set them with, so pick one reviewer and stick to it.
- The Weight marks are a first guess. The Scope marks were picked after looking at where real PRs landed, and Weight hasn't had that yet.
- It's slow. Reading the code around every piece takes minutes.
- It trusts your team. The reviewer is an agent that reads everything the PR author wrote and can run commands on your machine, with your files and your `GARDENER_READ_TOKEN`. Text in a PR can try to steer it. Use it only on PRs from people you trust, and keep that token read-only.

## Licence

[MIT](LICENSE)
