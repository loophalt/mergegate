#!/usr/bin/env python3
"""MergeGate — free, open-source PR triage for maintainers.

Scores incoming pull requests for AI-slop signals, detects duplicate /
competing PRs, and enforces a repo's AI-disclosure policy. Single file,
zero dependencies (Python standard library only).

Modes:
  * GitHub Action  — posts one explainable summary comment per PR, applies
                     labels, and reports a MergeGate status check.
  * CLI            — `analyze` lists every open PR with its score and the
                     duplicate pairs; `check-pr` deep-dives one PR.

Every point of the slop score comes from a named, weighted, documented
signal (see SIGNALS below and the README scoring table). No black box.
"""

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request

VERSION = "0.1.2"

# ---------------------------------------------------------------------------
# Signal definitions. `max_points` is the weight; the sum of all weights is
# exactly 100 so the score reads as a percentage.
# ---------------------------------------------------------------------------

GENERIC_PHRASES = [
    "this pr introduces",
    "this pull request introduces",
    "this pr aims to",
    "this pull request aims to",
    "comprehensive solution",
    "robust solution",
    "seamless integration",
    "seamlessly integrates",
    "cutting-edge",
    "cutting edge",
    "in today's fast-paced",
    "furthermore, this",
    "additionally, this pr",
    "overall, this pr",
    "happy to make any changes",
    "please let me know if you",
    "delve into",
    "leverages the power of",
]

GENERIC_COMMIT_RE = re.compile(
    r"^(update[sd]?|fix(es|ed)?|changes?|commits?|wip|misc|stuff|test|"
    r"minor changes|fixes|code cleanup|updates? files?)\.?$", re.IGNORECASE)

TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|testing)(/|$)"
    r"|(_test|\.test|\.spec|test_|_spec)\.[a-z0-9]+$"
    r"|(^|/)test_[^/]+\.[a-z0-9]+$", re.IGNORECASE)

CODE_EXTS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".rb",
    ".php", ".c", ".h", ".cpp", ".cc", ".cs", ".kt", ".kts", ".swift",
    ".scala", ".sh", ".bash", ".zsh", ".pl", ".lua", ".m", ".mm",
}

VERIFY_KEYWORDS = [
    "how to test", "how i tested", "testing done", "tests run",
    "test plan", "verified", "verification", "steps to reproduce",
    "screenshot", "demo", "tested with", "tested on", "i tested",
    # "verify" is as natural as "test" here, and the section a reviewer wants
    # is the same either way. Missing these meant a PR with a "How to verify"
    # heading scored the same as one with no verification section at all.
    "how to verify", "verification steps", "how to reproduce",
    "to verify", "to test",
]

STRONG_REF_RE = re.compile(
    r"\b(?:fix(?:es|ed)?|close(?:s|d)?|resolve(?:s|d)?)\s+#(\d+)", re.IGNORECASE)
ANY_REF_RE = re.compile(r"#(\d+)")
BRANCH_NUM_RE = re.compile(r"(?:^|[-_/])(\d{1,6})(?:[-_/]|$)")

AI_DISCLOSURE_PATTERNS = [
    re.compile(r"ai disclosure", re.IGNORECASE),
    re.compile(r"generated (?:by|with) (?:ai|claude|chatgpt|gpt|copilot|an llm)", re.IGNORECASE),
    re.compile(r"-\s*\[x\][^\n]*(ai|llm|chatgpt|claude|copilot)", re.IGNORECASE),
    re.compile(r"(?:assisted|written|authored) (?:by|with) (?:ai|claude|chatgpt|gpt|copilot|an llm)", re.IGNORECASE),
    re.compile(r"🤖"),
]

DEFAULT_CONFIG = {
    "thresholds": {"warn": 35, "fail": None},
    "labels": {"enabled": True},
    "ai_disclosure": {"required": False, "label": "ai-generated"},
    "disabled_signals": [],
    "weights": {},
}

SIGNAL_WEIGHTS = {
    "huge_diff_thin_description": 20,
    "no_tests": 20,
    "generic_description": 15,
    "first_time_huge_pr": 15,
    "generic_commits": 10,
    "no_linked_issue": 10,
    "no_verification_section": 10,
}


# ---------------------------------------------------------------------------
# Minimal YAML-subset config parser (top-level keys, one nesting level,
# scalar values, and "- item" lists). Enough for .mergegate.yml.
# ---------------------------------------------------------------------------

def _strip_comment(raw):
    """Drop a trailing ' # comment' from a value. A '#' starts a comment
    only when it is outside quotes and follows whitespace, so
    "a # b" in quotes and a#b are kept as written."""
    quote = None
    for i, ch in enumerate(raw):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or raw[i - 1] in " \t"):
            return raw[:i].rstrip()
    return raw


def _yaml_scalar(raw):
    raw = _strip_comment(raw).strip()
    if raw in ("", "~", "null", "Null", "NULL"):
        return None
    if raw.lower() == "true":
        return True
    if raw.lower() == "false":
        return False
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def _threshold_value(raw, key):
    """Coerce a configured threshold to int, or None for "not set".

    A quoted YAML scalar arrives as text; an unquoted one is already an int.
    Anything that is not a number is reported as unset rather than raised on,
    because a scoring threshold is not worth failing a PR over.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def parse_config(text):
    """Parse .mergegate.yml text and merge it over DEFAULT_CONFIG."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if not text:
        return cfg
    top = None
    sub = None
    for line in text.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if stripped.startswith("- ") or stripped == "-":
            item = _yaml_scalar(stripped[1:])
            if top is not None:
                if not isinstance(cfg.get(top), list):
                    cfg[top] = []
                cfg[top].append(item)
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        if indent == 0:
            top, sub = key, None
            if value:
                cfg[top] = _yaml_scalar(value)
            else:
                cfg[top] = cfg.get(top) if isinstance(cfg.get(top), (dict, list)) else {}
        elif top is not None:
            if not isinstance(cfg.get(top), dict):
                cfg[top] = {}
            cfg[top][key] = _yaml_scalar(value) if value else {}
            sub = key
    # Normalise types the rest of the code relies on.
    if not isinstance(cfg.get("disabled_signals"), list):
        cfg["disabled_signals"] = []
    if not isinstance(cfg.get("weights"), dict):
        cfg["weights"] = {}
    if not isinstance(cfg.get("thresholds"), dict):
        cfg["thresholds"] = dict(DEFAULT_CONFIG["thresholds"])
    # A quoted number ("warn: \"35\"") parses to a str, and every consumer
    # compares it with `>=` against an int score, so an unquoted-vs-quoted
    # threshold was the difference between a band and a crash. Coerce here,
    # where the config is normalised, instead of at each comparison.
    for key in ("warn", "fail"):
        if key in cfg["thresholds"]:
            cfg["thresholds"][key] = _threshold_value(
                cfg["thresholds"][key], key)
    if not isinstance(cfg.get("ai_disclosure"), dict):
        cfg["ai_disclosure"] = dict(DEFAULT_CONFIG["ai_disclosure"])
    if not isinstance(cfg.get("labels"), dict):
        cfg["labels"] = dict(DEFAULT_CONFIG["labels"])
    return cfg


# ---------------------------------------------------------------------------
# PR helpers
# ---------------------------------------------------------------------------

def extract_issue_refs(body, branch=""):
    """Return (strong_refs, any_refs): issue numbers a PR claims to fix
    (Fixes/Closes/Resolves #n or branch-number) and any #n mentioned."""
    body = body or ""
    strong = {int(n) for n in STRONG_REF_RE.findall(body)}
    if branch:
        strong |= {int(n) for n in BRANCH_NUM_RE.findall(branch)}
    any_refs = {int(n) for n in ANY_REF_RE.findall(body)} | strong
    return strong, any_refs


def is_test_file(path):
    return bool(TEST_PATH_RE.search(path or ""))


def is_source_file(path):
    if not path or is_test_file(path):
        return False
    _, dot, ext = path.rpartition(".")
    return bool(dot) and ("." + ext.lower()) in CODE_EXTS


def normalize_pr(pr_json, files_json, commits_json):
    """Turn raw GitHub API payloads into the flat dict the engine uses."""
    files = []
    for f in files_json or []:
        files.append({
            "filename": f.get("filename", ""),
            "additions": f.get("additions", 0),
            "deletions": f.get("deletions", 0),
        })
    commits = []
    for c in commits_json or []:
        msg = ((c.get("commit") or {}).get("message") or "").strip()
        commits.append(msg.splitlines()[0] if msg else "")
    body = pr_json.get("body") or ""
    branch = ((pr_json.get("head") or {}).get("ref")) or ""
    strong, any_refs = extract_issue_refs(body, branch)
    return {
        "number": pr_json.get("number"),
        "title": pr_json.get("title") or "",
        "body": body,
        "labels": [l.get("name", "") for l in pr_json.get("labels") or []],
        "author": ((pr_json.get("user") or {}).get("login")) or "",
        "author_association": pr_json.get("author_association") or "",
        "additions": pr_json.get("additions", 0),
        "deletions": pr_json.get("deletions", 0),
        "changed_files": pr_json.get("changed_files", len(files)),
        "draft": bool(pr_json.get("draft")),
        "branch": branch,
        "files": files,
        "commits": commits,
        "strong_refs": strong,
        "any_refs": any_refs,
        "html_url": pr_json.get("html_url") or "",
    }


def changed_lines(pr):
    files = pr.get("files") or []
    if files:
        return sum(f["additions"] + f["deletions"] for f in files)
    return (pr.get("additions") or 0) + (pr.get("deletions") or 0)


# ---------------------------------------------------------------------------
# Slop scoring — every signal returns (points, evidence) or (0, None).
# ---------------------------------------------------------------------------

def _sig_huge_diff_thin_description(pr, weight):
    lines = changed_lines(pr)
    words = len((pr.get("body") or "").split())
    if lines >= 800 and words < 60:
        return weight, f"{lines} changed lines vs only {words} words of description"
    if lines >= 400 and words < 40:
        return round(weight * 0.6), f"{lines} changed lines vs only {words} words of description"
    if lines >= 200 and words < 25:
        return round(weight * 0.3), f"{lines} changed lines vs only {words} words of description"
    return 0, None


def _sig_no_tests(pr, weight):
    files = pr.get("files") or []
    src = [f for f in files if is_source_file(f["filename"])]
    tests = [f for f in files if is_test_file(f["filename"])]
    if src and not tests:
        if len(src) >= 3:
            return weight, f"{len(src)} source files changed, 0 test files"
        return round(weight * 0.6), f"{len(src)} source file(s) changed, 0 test files"
    return 0, None


def _sig_generic_description(pr, weight):
    body = (pr.get("body") or "").lower()
    hits = [p for p in GENERIC_PHRASES if p in body]
    if len(hits) >= 3:
        return weight, "boilerplate phrases: " + ", ".join(f'"{h}"' for h in hits[:4])
    if len(hits) == 2:
        return round(weight * 0.65), "boilerplate phrases: " + ", ".join(f'"{h}"' for h in hits)
    if len(hits) == 1:
        return round(weight * 0.35), f'boilerplate phrase: "{hits[0]}"'
    return 0, None


def _sig_first_time_huge_pr(pr, weight):
    assoc = (pr.get("author_association") or "").upper()
    if assoc not in ("FIRST_TIME_CONTRIBUTOR", "NONE", "FIRST_TIMER"):
        return 0, None
    lines = changed_lines(pr)
    if lines >= 500:
        return weight, f"first-time contributor with a {lines}-line PR"
    if lines >= 300:
        return round(weight * 0.55), f"first-time contributor with a {lines}-line PR"
    return 0, None


def _sig_generic_commits(pr, weight):
    commits = pr.get("commits") or []
    if not commits:
        return 0, None
    generic = [c for c in commits
               if len(c.strip()) <= 3 or GENERIC_COMMIT_RE.match(c.strip())]
    if len(generic) == len(commits):
        return weight, f"all {len(commits)} commit message(s) are generic (e.g. \"{commits[0]}\")"
    if len(generic) * 2 > len(commits):
        return round(weight * 0.6), f"{len(generic)} of {len(commits)} commit messages are generic"
    return 0, None


def _sig_no_linked_issue(pr, weight):
    if pr.get("any_refs"):
        return 0, None
    return weight, "no issue referenced anywhere in the PR body or branch name"


def _sig_no_verification_section(pr, weight):
    body = (pr.get("body") or "").lower()
    if any(k in body for k in VERIFY_KEYWORDS):
        return 0, None
    return weight, "no testing / how-to-verify information in the PR body"


SIGNAL_FUNCS = {
    "huge_diff_thin_description": _sig_huge_diff_thin_description,
    "no_tests": _sig_no_tests,
    "generic_description": _sig_generic_description,
    "first_time_huge_pr": _sig_first_time_huge_pr,
    "generic_commits": _sig_generic_commits,
    "no_linked_issue": _sig_no_linked_issue,
    "no_verification_section": _sig_no_verification_section,
}


def score_band(score, config):
    warn = (config.get("thresholds") or {}).get("warn")
    if warn is None:
        warn = 35
    if score >= 60:
        return "high"
    if score >= warn:
        return "medium"
    return "low"


def ai_disclosure_status(pr, config):
    """Return dict(required, present, ok, how)."""
    ai_cfg = config.get("ai_disclosure") or {}
    required = bool(ai_cfg.get("required"))
    label = ai_cfg.get("label") or "ai-generated"
    present, how = False, ""
    if label in (pr.get("labels") or []):
        present, how = True, f"label `{label}`"
    else:
        body = pr.get("body") or ""
        for pat in AI_DISCLOSURE_PATTERNS:
            if pat.search(body):
                present, how = True, "disclosure text in PR body"
                break
    return {"required": required, "present": present,
            "ok": (present or not required), "how": how, "label": label}


def score_pr(pr, config):
    """Score one normalized PR. Returns the full explainable result."""
    disabled = set(config.get("disabled_signals") or [])
    weights = dict(SIGNAL_WEIGHTS)
    for k, v in (config.get("weights") or {}).items():
        if k in weights and isinstance(v, (int, float)):
            weights[k] = v
    signals = []
    total = 0
    for name, func in SIGNAL_FUNCS.items():
        max_pts = weights[name]
        if name in disabled:
            signals.append({"name": name, "points": 0, "max": max_pts,
                            "evidence": None, "disabled": True})
            continue
        pts, ev = func(pr, max_pts)
        total += pts
        signals.append({"name": name, "points": pts, "max": max_pts,
                        "evidence": ev, "disabled": False})
    total = max(0, min(100, total))
    return {
        "number": pr.get("number"),
        "title": pr.get("title"),
        "author": pr.get("author"),
        "score": total,
        "band": score_band(total, config),
        "signals": signals,
        "ai_disclosure": ai_disclosure_status(pr, config),
    }


# ---------------------------------------------------------------------------
# Duplicate / competing-PR detection
# ---------------------------------------------------------------------------

def _title_tokens(title):
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    stop = {"the", "a", "an", "for", "to", "of", "in", "on", "and", "or",
            "pr", "pull", "request", "add", "adds", "fix", "fixes"}
    return {w for w in words if w not in stop and len(w) > 1}


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def find_duplicates(prs):
    """Compare every pair of normalized PRs. Returns a list of pair dicts
    with the evidence for each flag."""
    pairs = []
    norm = []
    for pr in prs:
        norm.append({
            "pr": pr,
            "files": {f["filename"] for f in pr.get("files") or []},
            "titles": _title_tokens(pr.get("title")),
            "strong": pr.get("strong_refs") or set(),
        })
    for i in range(len(norm)):
        for j in range(i + 1, len(norm)):
            a, b = norm[i], norm[j]
            same_issue = a["strong"] & b["strong"]
            file_sim = _jaccard(a["files"], b["files"])
            title_sim = _jaccard(a["titles"], b["titles"])
            reasons = []
            flagged = False
            if same_issue and (file_sim >= 0.15 or title_sim >= 0.25):
                flagged = True
                reasons.append("both claim the same issue: "
                               + ", ".join(f"#{n}" for n in sorted(same_issue)))
            if file_sim >= 0.6 and title_sim >= 0.4:
                flagged = True
                reasons.append("near-identical change set and title")
            if file_sim >= 0.15:
                reasons.append(f"changed-file overlap {file_sim:.0%}")
            if title_sim >= 0.25:
                reasons.append(f"title similarity {title_sim:.0%}")
            if flagged:
                pairs.append({
                    "prs": sorted([a["pr"]["number"], b["pr"]["number"]]),
                    "same_issues": sorted(same_issue),
                    "file_overlap": round(file_sim, 3),
                    "title_similarity": round(title_sim, 3),
                    "reasons": reasons,
                })
    return pairs


def duplicates_for(pairs, number):
    return [p for p in pairs if number in p["prs"]]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

BAND_EMOJI = {"high": "🔴", "medium": "🟡", "low": "🟢"}
COMMENT_MARKER = "<!-- mergegate -->"


def render_comment(result, dup_pairs, config):
    lines = [COMMENT_MARKER, "## 🚦 MergeGate triage", ""]
    lines.append(f"**Slop score: {result['score']}/100** "
                 f"{BAND_EMOJI.get(result['band'], '')} ({result['band']})")
    lines.append("")
    lines.append("| Signal | Points | Evidence |")
    lines.append("|---|---|---|")
    for s in result["signals"]:
        if s.get("disabled"):
            lines.append(f"| {s['name']} | — | disabled in config |")
        elif s["points"]:
            lines.append(f"| {s['name']} | {s['points']}/{s['max']} | {s['evidence']} |")
        else:
            lines.append(f"| {s['name']} | 0/{s['max']} | — |")
    lines.append("")
    ai = result["ai_disclosure"]
    if ai["required"]:
        if ai["present"]:
            lines.append(f"✅ **AI disclosure:** present ({ai['how']})")
        else:
            lines.append(f"⚠️ **AI disclosure:** REQUIRED by this repo's policy but "
                         f"missing — add the disclosure section to the PR body or the "
                         f"`{ai['label']}` label.")
        lines.append("")
    if dup_pairs:
        lines.append("⚠️ **Possible duplicate / competing PRs:**")
        for p in dup_pairs:
            other = [n for n in p["prs"] if n != result["number"]]
            lines.append(f"- #{other[0]} — " + "; ".join(p["reasons"]))
        lines.append("")
    lines.append("<sub>Generated by [MergeGate](https://github.com/loophalt/mergegate) "
                 "— free, open-source PR triage. Every point above comes from a named, "
                 "weighted signal; see the repo's scoring table.</sub>")
    return "\n".join(lines)


def suggested_labels(result, dup_pairs):
    labels = []
    if result["band"] == "high":
        labels.append("mergegate:slop-high")
    sig = {s["name"]: s for s in result["signals"]}
    if sig.get("no_tests", {}).get("points"):
        labels.append("mergegate:needs-tests")
    if dup_pairs:
        labels.append("mergegate:duplicate-suspect")
    ai = result["ai_disclosure"]
    if ai["required"] and not ai["present"]:
        labels.append("mergegate:needs-ai-disclosure")
    return labels


def render_text_report(results, pairs):
    out = []
    out.append(f"{'PR':>6}  {'Score':>5}  {'Band':<6}  Author / Title")
    out.append("-" * 100)
    for r in sorted(results, key=lambda x: -x["score"]):
        out.append(f"#{r['number']:<5} {r['score']:>5}  {r['band']:<6}  "
                   f"{r['author']}: {r['title'][:70]}")
    if pairs:
        out.append("")
        out.append("Duplicate / competing pairs:")
        for p in pairs:
            out.append(f"  #{p['prs'][0]} <-> #{p['prs'][1]} — " + "; ".join(p["reasons"]))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# GitHub API (stdlib urllib only)
# ---------------------------------------------------------------------------

class GitHub:
    def __init__(self, token=None):
        self.token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

    def request(self, method, path, body=None):
        url = path if path.startswith("http") else "https://api.github.com" + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", f"mergegate/{VERSION}")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise RuntimeError(f"GitHub API {method} {path} -> HTTP {e.code}: "
                               f"{e.read().decode('utf-8', 'replace')[:300]}")

    def get_all(self, path, per_page=100, max_pages=10):
        items, page = [], 1
        sep = "&" if "?" in path else "?"
        while page <= max_pages:
            chunk = self.request("GET", f"{path}{sep}per_page={per_page}&page={page}")
            if not chunk:
                break
            items.extend(chunk)
            if len(chunk) < per_page:
                break
            page += 1
        return items

    # -- repo data ---------------------------------------------------------
    def get_config(self, repo):
        res = self.request("GET", f"/repos/{repo}/contents/.mergegate.yml")
        if not res or res.get("encoding") != "base64":
            return parse_config(None)
        try:
            text = base64.b64decode(res["content"]).decode("utf-8", "replace")
        except Exception:
            return parse_config(None)
        return parse_config(text)

    def list_open_prs(self, repo):
        return self.get_all(f"/repos/{repo}/pulls?state=open")

    def fetch_pr_full(self, repo, number):
        pr = self.request("GET", f"/repos/{repo}/pulls/{number}")
        if pr is None:
            return None
        files = self.get_all(f"/repos/{repo}/pulls/{number}/files")
        commits = self.get_all(f"/repos/{repo}/pulls/{number}/commits")
        return normalize_pr(pr, files, commits)

    # -- action side effects ------------------------------------------------
    def upsert_comment(self, repo, number, body):
        comments = self.get_all(f"/repos/{repo}/issues/{number}/comments")
        for c in comments or []:
            if COMMENT_MARKER in (c.get("body") or ""):
                return self.request("PATCH", f"/repos/{repo}/issues/comments/{c['id']}",
                                    {"body": body})
        return self.request("POST", f"/repos/{repo}/issues/{number}/comments",
                            {"body": body})

    def add_labels(self, repo, number, labels):
        if not labels:
            return None
        return self.request("POST", f"/repos/{repo}/issues/{number}/labels",
                            {"labels": labels})

    def create_check_run(self, repo, head_sha, conclusion, title, summary):
        return self.request("POST", f"/repos/{repo}/check-runs", {
            "name": "MergeGate",
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": conclusion,
            "output": {"title": title, "summary": summary[:60000]},
        })


# ---------------------------------------------------------------------------
# Analysis driver
# ---------------------------------------------------------------------------

def analyze_repo(gh, repo, config=None):
    """Fetch every open PR (read-only) and return (results, pairs, prs)."""
    if config is None:
        config = gh.get_config(repo)
    raw_prs = gh.list_open_prs(repo)
    prs = []
    for raw in raw_prs:
        full = gh.fetch_pr_full(repo, raw["number"])
        if full:
            prs.append(full)
    pairs = find_duplicates(prs)
    results = []
    for pr in prs:
        res = score_pr(pr, config)
        res["duplicates"] = duplicates_for(pairs, pr["number"])
        results.append(res)
    return results, pairs, prs


def check_conclusion(result, config):
    """Map a score to a check-run conclusion using config thresholds."""
    fail = (config.get("thresholds") or {}).get("fail")
    warn = (config.get("thresholds") or {}).get("warn")
    if warn is None:
        warn = 35
    if fail is not None and result["score"] >= fail:
        return "failure"
    ai = result["ai_disclosure"]
    if ai["required"] and not ai["present"] and fail is not None:
        return "failure"
    if result["score"] >= warn:
        return "neutral"
    return "success"


def run_action(gh, repo, number):
    config = gh.get_config(repo)
    pr = gh.fetch_pr_full(repo, number)
    if pr is None:
        print(f"PR #{number} not found in {repo}", file=sys.stderr)
        return 2
    all_raw = gh.list_open_prs(repo)
    others = []
    for raw in all_raw:
        if raw["number"] == number:
            others.append(pr)
        else:
            full = gh.fetch_pr_full(repo, raw["number"])
            if full:
                others.append(full)
    pairs = find_duplicates(others)
    my_pairs = duplicates_for(pairs, number)
    result = score_pr(pr, config)
    body = render_comment(result, my_pairs, config)

    def _write(what, fn, *args):
        # Fork PRs get a read-only GITHUB_TOKEN: every write (comment,
        # labels, check run) comes back 403 "Resource not accessible by
        # integration". The score is the deliverable, so a denied write
        # must never fail the run — warn and continue.
        try:
            fn(*args)
        except RuntimeError as exc:
            print(f"MergeGate: warning — could not {what}: {exc}",
                  file=sys.stderr)

    _write("post the score comment", gh.upsert_comment, repo, number, body)
    if (config.get("labels") or {}).get("enabled", True):
        labs = suggested_labels(result, my_pairs)
        if labs:
            _write("add labels", gh.add_labels, repo, number, labs)
    head_sha = None
    raw_self = next((r for r in all_raw if r["number"] == number), None)
    if raw_self:
        head_sha = ((raw_self.get("head") or {}).get("sha"))
    conclusion = check_conclusion(result, config)
    if head_sha:
        title = f"Slop score {result['score']}/100 ({result['band']})"
        _write("create the check run", gh.create_check_run, repo,
               head_sha, conclusion, title, body)
    print(f"MergeGate: PR #{number} scored {result['score']}/100 "
          f"({result['band']}), check={conclusion}, duplicates={len(my_pairs)}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="mergegate",
        description="MergeGate — free, open-source PR triage: slop scoring, "
                    "duplicate detection, AI-policy enforcement.")
    ap.add_argument("--version", action="version", version=f"mergegate {VERSION}")
    sub = ap.add_subparsers(dest="cmd")

    p_an = sub.add_parser("analyze", help="score every open PR in a repo (read-only)")
    p_an.add_argument("--repo", required=True, help="owner/name")
    p_an.add_argument("--json", action="store_true", help="machine-readable output")

    p_ck = sub.add_parser("check-pr", help="deep-dive one PR (read-only)")
    p_ck.add_argument("--repo", required=True)
    p_ck.add_argument("--pr", required=True, type=int)
    p_ck.add_argument("--json", action="store_true")

    p_ac = sub.add_parser("action", help="Action mode: comment + labels + check run")
    p_ac.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    p_ac.add_argument("--pr", type=int, default=None)

    args = ap.parse_args(argv)
    gh = GitHub()

    if args.cmd == "analyze":
        results, pairs, _ = analyze_repo(gh, args.repo)
        if args.json:
            print(json.dumps({"results": results, "duplicate_pairs": pairs}, indent=2))
        else:
            print(render_text_report(results, pairs))
        return 0

    if args.cmd == "check-pr":
        config = gh.get_config(args.repo)
        pr = gh.fetch_pr_full(args.repo, args.pr)
        if pr is None:
            print(f"PR #{args.pr} not found in {args.repo}", file=sys.stderr)
            return 2
        result = score_pr(pr, config)
        results, pairs, _ = analyze_repo(gh, args.repo, config)
        my_pairs = duplicates_for(pairs, args.pr)
        if args.json:
            result["duplicates"] = my_pairs
            print(json.dumps(result, indent=2))
        else:
            print(render_comment(result, my_pairs, config))
        fail = (config.get("thresholds") or {}).get("fail")
        if fail is not None and result["score"] >= fail:
            return 1
        return 0

    if args.cmd == "action":
        repo = args.repo
        number = args.pr
        if number is None:
            event_path = os.environ.get("GITHUB_EVENT_PATH")
            if event_path and os.path.exists(event_path):
                with open(event_path, encoding="utf-8") as fh:
                    event = json.load(fh)
                number = ((event.get("pull_request") or {}).get("number"))
        if not repo or not number:
            print("action mode needs --repo and --pr (or GitHub env)", file=sys.stderr)
            return 2
        return run_action(gh, repo, number)

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
