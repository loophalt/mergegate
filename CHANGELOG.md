# Changelog

## 0.1.1 — 2026-12-05

### Fixed

- **A trailing `# comment` after a value in `.mergegate.yml` is ignored (fixes #1)** — the comment used to stay part of the value. `required: false  # note` became a non-empty string, which counted as true, so AI disclosure was enforced in a config that turned it off. `warn: 35  # note` became text, and the scoring crashed with `TypeError: '>=' not supported between instances of 'int' and 'str'`. A `#` starts a comment only after whitespace and outside quotes. Text thresholds are still not coerced.

## 0.1.0 — 2026-12-03

First release.

- **Slop scoring** — 7 named, weighted, explainable signals summing to a
  0–100 score: huge-diff/thin-description, no tests, generic description,
  first-time huge PR, generic commits, no linked issue, no verification
  section.
- **Duplicate / competing-PR detection** — shared linked issue plus
  changed-file (Jaccard) and title similarity, reported with evidence.
- **AI-policy enforcement** — `.mergegate.yml` can require an AI
  disclosure (body section, checked checkbox, or label).
- **GitHub Action** — one updatable summary comment per PR, suggested
  `mergegate:*` labels, and a `MergeGate` status check driven by
  configurable warn/fail thresholds.
- **CLI** — `analyze` (all open PRs, read-only) and `check-pr` (single
  PR deep-dive), with `--json` output.
- Single-file, zero-dependency Python; fixture-driven selftest (13 tests).
- Dogfooded read-only against loophalt/loophalt's live PR queue.
