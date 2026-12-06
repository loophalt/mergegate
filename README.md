<h1 align="center">🚦 MergeGate</h1>

<p align="center">
  <b>Free, open-source PR triage for maintainers drowning in AI-generated pull requests.</b><br>
  Slop scoring · duplicate / competing-PR detection · AI-policy enforcement<br>
  Single-file Python. Zero dependencies. One GitHub Action.
</p>

---

## Part of the Loophalt family

MergeGate is maintained in the [loophalt](https://github.com/loophalt) org
alongside its sister project
**[Loophalt](https://github.com/loophalt/loophalt)** — the zero-dependency
security scanner with 112 rules
([frinjo.me/loophalt](https://frinjo.me/loophalt)). Loophalt guards your
code; MergeGate guards your review queue.

## The problem

Open-source maintainers are being flooded. AI coding tools let anyone
generate a 1,000-line pull request in minutes — and maintainers pay for
those minutes with hours of review. One major vendor reports reviewing
**597,228 open-source PRs in a single month** and sells "AI slop
detection" and "triage" as paid SaaS features. Meanwhile, a study of 50
major open-source projects (pnpm, Nuxt, ESLint, curl, Neovim, …) found
**13 of them have already hand-written AI-contribution policies** —
disclosure rules, bans, block threats — with no tooling to enforce them.

MergeGate is the missing tooling: a free gate that sits in front of your
review queue and tells you, for every PR, **how much of your attention it
deserves — and why, line by line.**

## What it does

### 1. Slop score (0–100), fully explainable

Every point comes from a named, weighted signal. No black box, no LLM
call, no vibes — the comment on the PR shows the exact breakdown.

| Signal | Weight | Fires when |
|---|---|---|
| `huge_diff_thin_description` | 20 | Diff size dwarfs the description (≥800 lines vs <60 words at full weight; scaled tiers below that) |
| `no_tests` | 20 | Source files changed but zero test files (full weight at ≥3 source files) |
| `generic_description` | 15 | PR body is boilerplate — "This PR introduces…", "comprehensive solution", "seamless integration", "happy to make any changes" (scaled by phrase count) |
| `first_time_huge_pr` | 15 | First-time contributor opens a ≥500-line PR (scaled tier at ≥300) |
| `generic_commits` | 10 | Commit messages are "update", "fix", "changes", "wip"… (all generic = full weight; majority = partial) |
| `no_linked_issue` | 10 | No issue referenced in the body or branch name |
| `no_verification_section` | 10 | Body says nothing about testing / how to verify the change |

Bands: **≥60 high**, **≥ warn-threshold (default 35) medium**, else low.

### 2. Duplicate / competing-PR detection

Maintainers don't just get slop — they get the *same* PR three times.
MergeGate compares every open PR against the others and flags pairs with
evidence:

- both PRs claim the **same issue** (`Fixes #n` / `Closes #n` / branch number), **and**
- their **changed-file overlap** (Jaccard) or **title similarity** is significant,

or the change set and title are near-identical even without a shared issue.
This exact failure mode — three competing implementations of one issue —
is what MergeGate was dogfooded on (see `dogfood-report.md` in the
project notes and the Loophalt repo's EVAL009 PR pile-up).

### 3. AI-policy enforcement

If your repo requires AI disclosure, say so once in `.mergegate.yml`:

```yaml
ai_disclosure:
  required: true
```

A PR passes with a disclosure section in the body, a checked AI checkbox,
or the `ai-generated` label. Otherwise MergeGate flags it in the comment,
applies `mergegate:needs-ai-disclosure`, and (with a fail threshold set)
fails the check.

### 4. Maintainer output

- **One summary comment** per PR (updated in place on re-runs): score
  breakdown table, duplicate warnings, policy status.
- **Labels**: `mergegate:slop-high`, `mergegate:duplicate-suspect`,
  `mergegate:needs-tests`, `mergegate:needs-ai-disclosure`.
- **Status check** named `MergeGate`: `success` / `neutral` / `failure`
  driven by your configured thresholds — make it a required check and
  high-slop PRs can't merge until a human overrides.

## Install (3 lines)

```yaml
# .github/workflows/mergegate.yml
on: { pull_request_target: { types: [opened, synchronize, reopened, edited, labeled, unlabeled] } }
permissions: { contents: read, pull-requests: write, issues: write, checks: write }
jobs: { triage: { runs-on: ubuntu-latest, steps: [ { uses: loophalt/mergegate@v0.1.2 } ] } }
```

That's the whole install.

> **Why `pull_request_target`?** Under plain `pull_request`, GitHub gives
> workflows on fork PRs a read-only token, so MergeGate's score comment
> and labels would be rejected — the check would pass but nothing would
> ever appear on the PR. `pull_request_target` runs in your repo's
> context with the write permissions above. It is safe here because
> MergeGate never checks out or executes PR code; it only reads PR data
> through the GitHub API. **Public repositories:** GitHub restricts
> this trigger by default — allow it once under
> *Settings → Actions → Actions policies* (create a policy with the
> `pull_request_target` event allowed). (A nicely formatted copy lives in
[`examples/workflow.yml`](examples/workflow.yml).) Configuration is
optional — drop a [`.mergegate.yml`](examples/mergegate.yml) in your repo
root to set thresholds, enforce AI disclosure, disable signals, or
re-weight them. Full reference: [docs/CONFIG.md](docs/CONFIG.md).

## CLI usage (no Action required)

```bash
# Score every open PR in a repo (read-only) and list duplicate pairs
GITHUB_TOKEN=ghp_… python3 mergegate.py analyze --repo loophalt/loophalt

# Deep-dive one PR — prints the same breakdown the Action would comment
GITHUB_TOKEN=ghp_… python3 mergegate.py check-pr --repo owner/name --pr 433

# Machine-readable
python3 mergegate.py analyze --repo owner/name --json
```

A token is only needed for private repos or higher rate limits; public
read-only analysis works without one.

## Why not just use CodeRabbit?

CodeRabbit is a good *reviewer* — and it charges for triage. MergeGate
is not a reviewer: it never comments on your code line-by-line. It is the
**gate before review**: free, open-source (MIT), self-hosted in your own
Actions runner, deterministic, and small enough to audit in one sitting
(one Python file, standard library only). Use both if you like — MergeGate
decides what deserves a human (or a paid bot) at all.

## Development

```bash
python3 -m unittest tests.selftest   # 13 tests, fixture-driven, no network
```

The engine (`score_pr`, `find_duplicates`, `parse_config`) is pure
functions over plain dicts — the GitHub layer is a thin shell, so every
behaviour is testable offline. Contributions welcome; see
[CONTRIBUTING.md](CONTRIBUTING.md). New signals must ship with fixtures
proving they fire on slop and stay silent on a clean PR.

## License

MIT © Loophalt contributors. From the makers of
[Loophalt](https://github.com/loophalt/loophalt), the zero-dependency
security scanner.
