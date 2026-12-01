"""Command line.

  python -m gardener prepare  collect the diff, line stats and PR metadata into a work directory
  python -m gardener score    score scope/weight JSONs, draw the charts and write report.md
  python -m gardener publish  post a finished review from a work directory to GitHub
  python -m gardener collect  count the added lines of a diff file
  python -m gardener card     draw the chart from result files already on disk
"""

import argparse
import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

from . import card, github, lines, look, scope, stack, weight

HERE = os.path.dirname(os.path.abspath(__file__))
PROMPTS = os.path.join(os.path.dirname(HERE), "prompts")
LOOK = os.path.join(HERE, "look.py")
LANE_LABELS = {
    "weight-code.json": "Production code",
    "weight-tests.json": "Tests",
    "weight-comments.json": "Comments and docs",
}
LANES = ("code", "tests", "comments")
SCOPE_RUNS = ("scope", "scope-2", "scope-3")
JUDGES = SCOPE_RUNS + tuple(f"weight-{lane}" for lane in LANES)
# What score writes. prepare removes these with the judges' folders, so nothing from an earlier run is read again.
SCORED = ("outcome.json", "report.md", "card-light.svg", "card-dark.svg", "stack.md")
PR_URL_RE = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")
REMOTE_RE = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$")


class Stop(Exception):
    """A reason the command cannot go on. It is printed without a traceback."""


def judge_out(work, name):
    """Each judge writes into a folder of its own, so no judge finds another one's result next to its inputs."""
    return os.path.join(work, "judges", name, f"{name}.json")


def existing(paths):
    return [p for p in paths if os.path.exists(p)]


def limits(text):
    lo, hi = (float(x) for x in text.split(","))
    if lo > hi:
        raise argparse.ArgumentTypeError("write the lower mark first, for example 20,30")
    return lo, hi


def other(text):
    """PATH[@REF][=WHAT IT IS] -> (path, ref, note)."""
    text, _, note = text.partition("=")
    path, _, ref = text.partition("@")
    return path, ref or "HEAD", note.strip()


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def parse_pr(value):
    """Parse a PR number ('123', '#123') or GitHub PR URL -> (number, github_repo_or_empty)."""
    if value is None:
        return None, ""
    text = str(value).strip()
    m = PR_URL_RE.search(text)
    if m:
        return int(m.group(2)), m.group(1)
    cleaned = text.lstrip("#")
    if cleaned.isdigit():
        return int(cleaned), ""
    raise ValueError(f"expected a PR number or GitHub PR URL, got {value!r}")


def remote_repo(repo, remote):
    """OWNER/NAME that `remote` points at, or empty."""
    r = subprocess.run(["git", "-C", repo, "remote", "get-url", remote], capture_output=True, text=True)
    found = REMOTE_RE.search(r.stdout.strip()) if r.returncode == 0 else None
    return found.group(1) if found else ""


def detect_github_repo(repo):
    return remote_repo(repo, "origin")


def remote_for(repo, github_repo):
    """The remote of `repo` that points at `github_repo`, preferring origin."""
    names = subprocess.run(["git", "-C", repo, "remote"], capture_output=True, text=True).stdout.split()
    for name in sorted(names, key=lambda n: n != "origin"):
        if remote_repo(repo, name).lower() == github_repo.lower():
            return name
    raise Stop(f"{repo} has no remote for {github_repo}; pass --repo with a checkout of that repository")


def detect_base(repo):
    r = subprocess.run(["git", "-C", repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    for candidate in ("origin/main", "origin/master", "main", "master"):
        if subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"], capture_output=True).returncode == 0:
            return candidate
    raise RuntimeError("could not detect a base branch; pass --base explicitly")


def has_commit(repo, ref):
    return subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], capture_output=True).returncode == 0


def diff_of(repo, base, head, spacing=False):
    """The pull request's diff. Without `spacing`, a line that only changed its spacing (a formatter
    re-aligning a struct, a block indented one level deeper) is not a change: nobody wrote it."""
    return sh("git", "-C", repo, "diff", *([] if spacing else ["-w"]), f"{base}...{head}")


def look_command(org, work, head_sha, allow_gh=False):
    """Command string for look.py, or None when org or a token is unavailable. The `gh` login is
    only handed to the reviewer when `allow_gh` says so; otherwise it needs GARDENER_READ_TOKEN."""
    if not (org and (os.environ.get("GARDENER_READ_TOKEN") or (allow_gh and look.gh_token()))):
        return None
    look_dir = os.path.join(work, "look")
    env = "GARDENER_ALLOW_GH_TOKEN=1 " if allow_gh else ""
    return f"{env}python3 {shlex.quote(LOOK)} --org {shlex.quote(org)} --dir {shlex.quote(look_dir)} --head-sha {head_sha}"


def stack_of(repo, remote, pr_number, github_repo, base_sha, work, no_stack=False):
    """Step 0. When the pull request is part of a stack: the commit its own lines start from, a
    line for the top of the review, questions for the owner, and a file for the reviewer.
    None when it stands alone, or when the stack cannot be read; the review then runs as before."""
    if not (pr_number and github_repo) or no_stack:
        return None
    try:
        prs = github.open_prs(github_repo)
        mine = next((p for p in prs if p["number"] == pr_number), None)
        if mine is None:
            return None
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        auth = ["-c", "http.extraheader=AUTHORIZATION: basic "
                + base64.b64encode(f"x-access-token:{token}".encode()).decode()] if token else []
        sh("git", "-C", repo, *auth, "fetch", "--quiet", remote,
           *(f'+refs/pull/{p["number"]}/head:refs/gardener/pr-{p["number"]}' for p in prs))
        memo = {}

        def contains(a, b):
            if (a, b) not in memo:
                memo[(a, b)] = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", a, b],
                                              capture_output=True).returncode == 0
            return memo[(a, b)]

        below, above = stack.find(pr_number, prs, contains)
        if not (below or above):
            return None
        base = below[0]["sha"] if below else base_sha
        own = diff_of(repo, base, mine["sha"])
        # A pull request above that was not rebased onto this head cannot be compared line by line.
        later = [(p["number"], sh("git", "-C", repo, "diff", "-w", "-U0", mine["sha"], p["sha"]))
                 for p in above if contains(mine["sha"], p["sha"])]
        facts = stack.changed_above(own, later)
        note, questions, text = stack.report(mine, below, above, facts, mine["base"])
    except (RuntimeError, subprocess.CalledProcessError, OSError, KeyError, ValueError) as err:
        print(f"stack check skipped: {str(err).strip()[:200]}", file=sys.stderr)
        return None
    path = os.path.join(work, "stack.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return {"base": base, "note": note, "questions": questions, "file": path}


def near(share, marks, margin):
    return any(abs(share - m) <= margin for m in marks)


def load_weight_files(paths, stats):
    if not paths:
        return None
    findings, summaries = [], []
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            j = json.load(fh)
        findings += j.get("findings", [])
        base = os.path.basename(path)
        label = LANE_LABELS.get(base, base)
        summaries.append((label, str(j.get("summary", "")).strip()))
    return weight.model(stats, findings, summaries)


def render_report(sm, wm, scope_limits, weight_limits, note=""):
    """Markdown report for displaying directly in chat (no GitHub image branch required)."""
    s_state = card.outcome(sm["share"], scope_limits)
    w_state = card.outcome(wm["share"], weight_limits) if wm else "skip"
    out = [
        f'## Gardener review',
        "",
        f'- **Scope:** {weight.percent(sm["share"])}% beyond what it needs ({card.OUTCOME[s_state][1]}) — {sm["has"]} lines, needs {sm["need"]}'
        + (f', {sm["unsure"]} unsure' if sm["unsure"] else ""),
    ]
    if wm:
        out.append(f'- **Weight:** {weight.percent(wm["share"])}% of added lines flagged ({card.OUTCOME[w_state][1]}) — {wm["flagged"]} of {wm["base"]} lines')
    else:
        out.append(f'- **Weight:** not run (starts once scope is under {scope_limits[1]:g}%)')
    out.append("")
    if note:
        out += [f"_{note}_", ""]
    out += [f'**Purpose.** {sm["purpose"]}', ""]
    if sm.get("skipped"):
        out += [f'_{sm["skipped"]} added lines are in skipped paths and left out of both scores._', ""]

    if sm["over"]:
        def where(r):
            spans = sorted(((x["file"], int(x["start"]), int(x["end"])) for x in r["ranges"]), key=lambda t: -(t[2] - t[1]))
            links = [f"`{f}:{a}-{b}`" for f, a, b in spans[:3]]
            return "<br>".join(links) + (f"<br>and {len(spans) - 3} more" if len(spans) > 3 else "")

        need = lambda r: r["needs"] if r["role"] == "core" else ("0" if r["role"] == "beyond" else "?")
        out += ["### Where the extra lines are", "", "| Piece | Finding (has → needs) | Why | Where |", "|---|---|---|---|"]
        out += [f'| **{github.cell(r["name"])}** | {r["kind"]}<br>{r["has"]} → {need(r)} | {github.cell(r["why"])} | {where(r)} |'
                for r in sm["over"]]
        out.append("")

    if sm["decisions"]:
        out += ["### Questions for the owner", ""]
        out += [f"{i}. {q}" for i, q in enumerate(sm["decisions"], 1)]
        out.append("")

    if wm:
        out += ["### Weight findings", ""]
        tests, code = wm["tests_per_code"]
        if tests and code:
            ratio = f", about {tests / code:.0f} to 1" if tests >= 2 * code else ""
            out += [f"{tests} test lines for {code} lines of production code{ratio}.", ""]
        for name, text in wm["summaries"]:
            out.append(f"- **{name}.** {text}")
        if wm["summaries"]:
            out.append("")
        order = list(weight.CATEGORIES)
        for i, fd in enumerate(sorted(wm["kept"], key=lambda x: (order.index(x["category"]), x["file"], int(x["start"]))), 1):
            n = "1 line" if fd["lines"] == 1 else f'{fd["lines"]} lines'
            lo, hi = min(fd["hits"]), max(fd["hits"])
            loc = f'{fd["file"]}:{lo}' if lo == hi else f'{fd["file"]}:{lo}-{hi}'
            why = str(fd.get("reason", "")) + (f' See `{fd["see"]}`.' if fd.get("see") else "")
            out.append(f'{i}. **{weight.CATEGORIES[fd["category"]][1]}** (`{loc}`, {n}) — {why}')
        out.append("")

    return "\n".join(out).rstrip() + "\n"


def cmd_prepare(args):
    work = os.path.realpath(args.work)
    repo = os.path.realpath(args.repo)
    os.makedirs(work, exist_ok=True)
    shutil.rmtree(os.path.join(work, "judges"), ignore_errors=True)
    for path in existing(os.path.join(work, name) for name in SCORED):
        os.remove(path)

    pr_number, url_repo = parse_pr(args.pr)
    github_repo = args.github_repo or url_repo or detect_github_repo(repo)
    org = args.org or (github_repo.partition("/")[0] if github_repo else "")

    title = args.title
    description = args.description_text()
    base = args.base
    head = args.head
    for flag, ref in (("--base", base), ("--head", head)):
        if ref and not has_commit(repo, ref):
            raise Stop(f"{flag} {ref} is not a commit in {repo}")

    remote = None
    if pr_number is not None:
        if not github_repo:
            raise Stop(f"cannot tell which GitHub repository PR #{pr_number} is in; pass --github-repo or a PR URL")
        remote = remote_for(repo, github_repo)
        info = json.loads(sh("gh", "pr", "view", str(pr_number), "--repo", github_repo,
                             "--json", "title,body,baseRefName,baseRefOid,headRefOid"))
        title = title or info.get("title", "")
        description = description or info.get("body", "")
        # The review is of the exact commits GitHub shows, never of whatever a branch name points at locally.
        wanted = []
        if not head:
            head = info["headRefOid"]
            wanted.append(("head", head, f"+refs/pull/{pr_number}/head:refs/gardener/pr-{pr_number}"))
        if not base:
            base = info["baseRefOid"]
            wanted.append(("base", base, info["baseRefName"]))
        for what, sha, refspec in wanted:
            if not has_commit(repo, sha):
                sh("git", "-C", repo, "fetch", "--quiet", remote, refspec)
            if not has_commit(repo, sha):
                raise Stop(f"the {what} of PR #{pr_number} ({sha[:12]}) is not in {repo} after fetching from {remote}; "
                           "the pull request may have moved, run prepare again")
    else:
        base = base or detect_base(repo)
        head = head or "HEAD"

    base_sha = sh("git", "-C", repo, "rev-parse", f"{base}^{{commit}}").strip()
    head_sha = sh("git", "-C", repo, "rev-parse", f"{head}^{{commit}}").strip()

    if not title:
        title = sh("git", "-C", repo, "log", "-1", "--format=%s", head_sha).strip()
    if not description:
        description = sh("git", "-C", repo, "log", "--format=%s%n%b", f"{base_sha}..{head_sha}").strip()

    stacked = stack_of(repo, remote, pr_number, github_repo, base_sha, work, no_stack=args.no_stack)
    own_base = stacked["base"] if stacked else base_sha
    diff = diff_of(repo, own_base, head_sha)
    stats = lines.collect(diff, repo, head_sha, args.only or (), args.skip or ())
    lines.write(stats, work)
    with open(os.path.join(work, "pr.diff"), "w", encoding="utf-8") as fh:
        fh.write(diff)
    with open(os.path.join(work, "desc.md"), "w", encoding="utf-8") as fh:
        fh.write(f"# {title}\n\n{description}\n")

    written = sum(f["code"] + f["doc"] + f["prose"] for f in stats["files"] if f["bucket"] not in lines.UNCOUNTED)
    others = [(os.path.realpath(path), ref, note) for path, ref, note in (other(o) for o in args.other or [])]
    lanes = {
        "code": any(f["bucket"] == "production" and f["code"] for f in stats["files"]),
        "tests": any(f["bucket"] == "tests" and f["added"] for f in stats["files"]),
        "comments": any(f["doc"] or f["prose"] for f in stats["files"] if f["bucket"] not in lines.UNCOUNTED),
    }

    prep = {
        "repo": repo,
        "base": base_sha,
        "own_base": own_base,
        "head_sha": head_sha,
        "pr": pr_number,
        "github_repo": github_repo,
        "org": org,
        "work": work,
        "prompts_dir": PROMPTS,
        "added": os.path.join(work, "added.txt"),
        "diff": os.path.join(work, "pr.diff"),
        "desc": os.path.join(work, "desc.md"),
        "stack": stacked["file"] if stacked else None,
        "stack_note": stacked["note"] if stacked else "",
        "stack_questions": stacked["questions"] if stacked else [],
        "look": look_command(org, work, head_sha, args.allow_gh_token),
        "others": [{"path": p, "ref": ref, "note": note} for p, ref, note in others],
        "judges": {name: judge_out(work, name) for name in JUDGES},
        "written": written,
        "min_lines": args.min_lines,
        "below_min_lines": written < args.min_lines,
        "lanes": lanes,
    }
    for path in prep["judges"].values():
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(os.path.join(work, "prep.json"), "w", encoding="utf-8") as fh:
        json.dump(prep, fh, indent=2)
    print(json.dumps(prep, indent=2))
    return 0


def cmd_score(args):
    work = os.path.realpath(args.work)
    with open(os.path.join(work, "stats.json"), encoding="utf-8") as fh:
        stats = json.load(fh)
    prep_path = os.path.join(work, "prep.json")
    if os.path.exists(prep_path):
        with open(prep_path, encoding="utf-8") as fh:
            prep = json.load(fh)
    else:
        prep = {}
    # A score that stops must not leave the last one behind for publish to post.
    for path in existing([os.path.join(work, "outcome.json")]):
        os.remove(path)
    judges = prep.get("judges") or {name: judge_out(work, name) for name in JUDGES}

    scope_paths = list(args.scope or existing(judges[name] for name in SCOPE_RUNS))
    if not scope_paths:
        raise Stop("no scope result files found in work directory")
    if len(scope_paths) == 2:
        raise Stop("found 2 scope runs; a borderline rerun needs both extra runs before it can be scored")

    scored = []
    for path in scope_paths:
        with open(path, encoding="utf-8") as fh:
            scored.append((path, scope.model(stats, json.load(fh))))
    scored.sort(key=lambda item: item[1]["share"])
    chosen_scope, sm = scored[(len(scored) - 1) // 2]

    stack_qs = prep.get("stack_questions") or []
    if stack_qs:
        sm["decisions"] = list(stack_qs) + [q for q in sm["decisions"] if q not in stack_qs]
    note = " ".join(x for x in (args.note, prep.get("stack_note", "")) if x)

    needs_rerun = len(scored) == 1 and near(sm["share"], args.scope_limits, args.rerun_margin)
    s_state = card.outcome(sm["share"], args.scope_limits)

    weight_paths = list(args.weight or existing(judges[f"weight-{lane}"] for lane in LANES))
    if weight_paths and not args.weight:
        # A lane that never reported would score its lines as clean.
        missing = [lane for lane in LANES if (prep.get("lanes") or {}).get(lane)
                   and not os.path.exists(judges[f"weight-{lane}"])]
        if missing:
            raise Stop(f"weight results are missing for: {', '.join(missing)}; run those lanes before scoring")
    wm = load_weight_files(weight_paths, stats)
    w_state = card.outcome(wm["share"], args.weight_limits) if wm else "skip"

    card_light = os.path.join(work, "card-light.svg")
    card_dark = os.path.join(work, "card-dark.svg")
    for theme, out_path in (("light", card_light), ("dark", card_dark)):
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(card.render(sm, wm, theme, args.scope_limits, args.weight_limits))

    report_path = os.path.join(work, "report.md")
    with open(report_path, "w", encoding="utf-8") as fh:
        fh.write(render_report(sm, wm, args.scope_limits, args.weight_limits, note))

    outcome = {
        "scope": round(sm["share"], 2),
        "scope_outcome": s_state,
        "scope_label": card.OUTCOME[s_state][1],
        "chosen_scope": os.path.realpath(chosen_scope),
        "scope_runs": len(scored),
        "needs_rerun": needs_rerun,
        "run_weight": (not needs_rerun) and s_state != "fail" and wm is None,
        "weight": round(wm["share"], 2) if wm else None,
        "weight_outcome": w_state,
        "weight_label": card.OUTCOME[w_state][1] if wm else "Not run",
        "above_the_limit": "fail" in (s_state, w_state),
        "skipped": sm["skipped"],
        "report": report_path,
        "card_light": card_light,
        "card_dark": card_dark,
        # publish posts exactly what was scored.
        "scope_limits": list(args.scope_limits),
        "weight_limits": list(args.weight_limits),
        "note": note,
        "weight_files": [os.path.realpath(p) for p in weight_paths],
    }
    with open(os.path.join(work, "outcome.json"), "w", encoding="utf-8") as fh:
        json.dump(outcome, fh, indent=2)
    print(json.dumps(outcome, indent=2))
    return 0


def cmd_publish(args):
    work = os.path.realpath(args.work)
    with open(os.path.join(work, "prep.json"), encoding="utf-8") as fh:
        prep = json.load(fh)
    with open(os.path.join(work, "stats.json"), encoding="utf-8") as fh:
        stats = json.load(fh)
    with open(os.path.join(work, "outcome.json"), encoding="utf-8") as fh:
        outcome = json.load(fh)

    pr_number, url_repo = parse_pr(args.pr) if args.pr is not None else (prep.get("pr"), "")
    github_repo = args.github_repo or url_repo or prep.get("github_repo", "")
    if not (pr_number and github_repo):
        print("publish needs a PR number and GitHub repository (pass --pr and --github-repo, or run prepare with --pr)", file=sys.stderr)
        return 2

    with open(outcome["chosen_scope"], encoding="utf-8") as fh:
        sm = scope.model(stats, json.load(fh))
    stack_qs = prep.get("stack_questions") or []
    if stack_qs:
        sm["decisions"] = list(stack_qs) + [q for q in sm["decisions"] if q not in stack_qs]

    wm = load_weight_files(outcome["weight_files"], stats)
    cfg = {"scope_limits": tuple(outcome["scope_limits"]), "weight_limits": tuple(outcome["weight_limits"])}
    note = outcome["note"]
    # Comments are placed against the diff GitHub shows, which has the spacing changes in it.
    posted = diff_of(prep["repo"], prep["base"], prep["head_sha"], spacing=True)
    print(github.publish(github_repo, pr_number, prep["head_sha"], sm, wm, stats, posted, cfg, note, args.dry_run))
    return 0


def cmd_collect(args):
    with open(args.diff, encoding="utf-8", errors="replace") as fh:
        stats = lines.collect(fh.read(), args.repo, args.head)
    lines.write(stats, args.out)
    print(json.dumps(lines.totals(stats), indent=1))
    return 0


def cmd_card(args):
    with open(args.stats, encoding="utf-8") as fh:
        stats = json.load(fh)
    with open(args.scope, encoding="utf-8") as fh:
        sm = scope.model(stats, json.load(fh))
    wm = load_weight_files(args.weight or [], stats)
    for theme in ("light", "dark"):
        with open(f"{args.out}-{theme}.svg", "w", encoding="utf-8") as fh:
            fh.write(card.render(sm, wm, theme, args.scope_limits, args.weight_limits))
    print(f'scope {sm["share"]:.1f}%' + (f', weight {wm["share"]:.1f}%' if wm else ""))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="gardener", description="Review a pull request for scope and weight.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def marks(q):
        q.add_argument("--scope-limits", type=limits, default=(20, 30), metavar="OK,ABOVE", help="scope marks in percent (default 20,30)")
        q.add_argument("--weight-limits", type=limits, default=(10, 15), metavar="OK,ABOVE", help="weight marks in percent (default 10,15)")

    prp = sub.add_parser("prepare", help="prepare diff, line stats and metadata for a review")
    prp.add_argument("--repo", default=".", help="checkout of the repository under review")
    prp.add_argument("--pr", help="pull request number or GitHub PR URL")
    prp.add_argument("--base", help="base commit or branch (auto-detected if omitted)")
    prp.add_argument("--head", help="head commit or branch (defaults to PR head or HEAD)")
    prp.add_argument("--title", default="", help="pull request title")
    prp.add_argument("--description", default="", help="pull request description, or @FILE to read it from a file")
    prp.add_argument("--github-repo", default="", help="OWNER/NAME (auto-detected from --pr URL or origin)")
    prp.add_argument("--org", default="", help="GitHub organisation for look.py (default: owner of the repo)")
    prp.add_argument("--other", action="append", metavar="PATH[@REF][=NOTE]",
                     help="checkout of a service this code talks to, the ref to read and a few words on what it is; repeatable")
    prp.add_argument("--skip", action="append", metavar="PATTERN",
                     help="paths left out of both scores, for example lab/ or *.ipynb; repeatable")
    prp.add_argument("--only", action="append", metavar="PATTERN", help="when given, only these paths are counted; repeatable")
    prp.add_argument("--no-stack", action="store_true", help="skip stacked-PR detection")
    prp.add_argument("--allow-gh-token", action="store_true",
                     help="let the reviewer's look.py use your `gh` login when GARDENER_READ_TOKEN is not set")
    prp.add_argument("--min-lines", type=int, default=30, help="flag reviews with fewer written lines than this")
    prp.add_argument("--work", default=".gardener", help="directory for inputs, reviewer outputs and charts")
    prp.set_defaults(fn=cmd_prepare)

    sc = sub.add_parser("score", help="score scope and weight JSONs and render charts + report.md")
    sc.add_argument("--work", required=True, help="work directory created by prepare")
    sc.add_argument("--scope", action="append", help="scope JSON file(s); auto-discovered from --work if omitted")
    sc.add_argument("--weight", action="append", help="weight JSON file(s); auto-discovered from --work if omitted")
    sc.add_argument("--rerun-margin", type=float, default=5, help="recommend 2 extra scope runs when within this many points of a mark")
    sc.add_argument("--note", default="", help="a line shown above the chart")
    marks(sc)
    sc.set_defaults(fn=cmd_score)

    pub = sub.add_parser("publish", help="post the review from a work directory to GitHub")
    pub.add_argument("--work", required=True, help="work directory with prep.json, stats.json and outcome.json")
    pub.add_argument("--pr", help="pull request number or URL (defaults to prep.json)")
    pub.add_argument("--github-repo", default="", help="OWNER/NAME (defaults to prep.json)")
    pub.add_argument("--dry-run", action="store_true", help="do everything except post")
    pub.set_defaults(fn=cmd_publish)

    c = sub.add_parser("collect", help="count the added lines of a diff")
    c.add_argument("--diff", required=True)
    c.add_argument("--repo")
    c.add_argument("--head")
    c.add_argument("--out", required=True)
    c.set_defaults(fn=cmd_collect)

    k = sub.add_parser("card", help="draw the chart from results on disk")
    k.add_argument("--stats", required=True)
    k.add_argument("--scope", required=True)
    k.add_argument("--weight", nargs="*", help="weight result files, one per run")
    k.add_argument("--out", required=True, help="path prefix; writes PREFIX-light.svg and PREFIX-dark.svg")
    marks(k)
    k.set_defaults(fn=cmd_card)

    args = p.parse_args(argv)
    if args.cmd == "prepare":
        d = args.description
        args.description_text = lambda: open(d[1:], encoding="utf-8").read() if d.startswith("@") else d
    try:
        return args.fn(args)
    except Stop as err:
        print(f"gardener {args.cmd}: {err}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as err:
        print(f"gardener {args.cmd}: {shlex.join(err.cmd)} failed: {(err.stderr or '').strip()}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
