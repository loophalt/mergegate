"""MergeGate selftest — run: python3 -m unittest tests.selftest"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mergegate as mg  # noqa: E402


def make_pr(number=1, title="", body="", labels=None, assoc="MEMBER",
            branch="", files=None, commits=None, additions=None, deletions=None):
    files = files or []
    if additions is None:
        additions = sum(f["additions"] for f in files)
    if deletions is None:
        deletions = sum(f["deletions"] for f in files)
    pr_json = {
        "number": number, "title": title, "body": body,
        "labels": [{"name": n} for n in (labels or [])],
        "user": {"login": "someone"}, "author_association": assoc,
        "additions": additions, "deletions": deletions,
        "changed_files": len(files), "draft": False,
        "head": {"ref": branch}, "html_url": "https://example.invalid/pr",
    }
    files_json = [{"filename": f["filename"], "additions": f["additions"],
                   "deletions": f["deletions"]} for f in files]
    commits_json = [{"commit": {"message": m}} for m in (commits or [])]
    return mg.normalize_pr(pr_json, files_json, commits_json)


def F(name, add=10, dele=0):
    return {"filename": name, "additions": add, "deletions": dele}


DEFAULT = mg.parse_config(None)


class SlopScoreTests(unittest.TestCase):
    def test_obvious_slop_scores_max(self):
        pr = make_pr(
            title="Big update",
            body=("This PR introduces a comprehensive solution. Furthermore, "
                  "this PR leverages the power of seamless integration."),
            assoc="FIRST_TIME_CONTRIBUTOR",
            files=[F(f"src/mod{i}.py", 200, 0) for i in range(5)],
            commits=["update", "fix"],
        )
        res = mg.score_pr(pr, DEFAULT)
        self.assertEqual(res["score"], 100)
        self.assertEqual(res["band"], "high")
        fired = {s["name"] for s in res["signals"] if s["points"] > 0}
        self.assertEqual(fired, {
            "huge_diff_thin_description", "no_tests", "generic_description",
            "first_time_huge_pr", "generic_commits", "no_linked_issue",
            "no_verification_section"})

    def test_verify_wording_counts_as_a_verification_section(self):
        """A PR that says "How to verify" has a verification section.

        The keyword list only knew "how to test"/"tested with"/"verified", so a
        body with a `## How to verify` heading followed by repro steps scored
        the full `no_verification_section` penalty - the same as a PR with no
        verification information at all.
        """
        for heading in ("How to verify", "Verification steps",
                        "How to reproduce", "Steps to verify:",
                        "To test:"):
            with self.subTest(heading=heading):
                pr = make_pr(
                    title="Fix CSV parser dropping quoted-newline rows",
                    body=(f"Fixes #42. {heading}\n"
                          "1. scan the fixture\n2. run the suite"),
                    assoc="COLLABORATOR",
                    files=[F("lib/parser.py", 20, 5)],
                    commits=["Fix CSV parser dropping quoted-newline rows"],
                )
                res = mg.score_pr(pr, DEFAULT)
                fired = {s["name"] for s in res["signals"] if s["points"] > 0}
                self.assertNotIn("no_verification_section", fired, fired)

    def test_no_verification_section_still_fires_without_any(self):
        """The counterpart: a body with none of the phrases is still scored."""
        pr = make_pr(
            title="Fix CSV parser dropping quoted-newline rows",
            body=("Fixes #42. This change tracks quote state in the row loop "
                  "and updates the parser accordingly."),
            assoc="COLLABORATOR",
            files=[F("lib/parser.py", 20, 5)],
            commits=["Fix CSV parser dropping quoted-newline rows"],
        )
        res = mg.score_pr(pr, DEFAULT)
        fired = {s["name"] for s in res["signals"] if s["points"] > 0}
        self.assertIn("no_verification_section", fired)

    def test_clean_pr_scores_low(self):
        pr = make_pr(
            title="Fix CSV parser dropping quoted-newline rows",
            body=("Fixes #42. The parser dropped rows when a quoted field "
                  "contained a newline. This change tracks quote state in "
                  "the row loop. How I tested: added regression tests and "
                  "ran the full unittest suite — all green."),
            assoc="COLLABORATOR",
            files=[F("lib/parser.py", 40, 12), F("tests/test_parser.py", 60, 0)],
            commits=["Fix CSV parser dropping quoted-newline rows",
                     "Add regression tests for quoted fields"],
        )
        res = mg.score_pr(pr, DEFAULT)
        self.assertLessEqual(res["score"], 10)
        self.assertEqual(res["band"], "low")
        self.assertTrue(all(s["points"] == 0 for s in res["signals"]))

    def test_score_explainable(self):
        pr = make_pr(title="x", body="", files=[F("a.py", 5, 0)], commits=[])
        res = mg.score_pr(pr, DEFAULT)
        self.assertEqual(sum(s["max"] for s in res["signals"]), 100)
        for s in res["signals"]:
            if s["points"]:
                self.assertTrue(s["evidence"])


class DuplicateTests(unittest.TestCase):
    def _pair(self):
        a = make_pr(
            number=410, title="EVAL009: PHP create_function() detection",
            body="Fixes #371. Adds the rule.",
            files=[F("loophalt.py", 90, 5), F("tests/selftest.py", 30, 0),
                   F("README.md", 4, 1)],
            commits=["Add EVAL009 rule"])
        b = make_pr(
            number=433, title="EVAL009 PHP create_function with user input",
            body="Fixes #371 — same rule, different approach.",
            files=[F("loophalt.py", 120, 8), F("tests/selftest.py", 35, 0),
                   F("REFERENCE.md", 6, 0)],
            commits=["Implement EVAL009"])
        c = make_pr(
            number=500, title="Bump version in docs",
            body="Refs #900. Docs only.",
            files=[F("docs/guide.md", 2, 2)], commits=["docs bump"])
        return a, b, c

    def test_duplicate_pair_detected_with_evidence(self):
        a, b, c = self._pair()
        pairs = mg.find_duplicates([a, b, c])
        self.assertEqual(len(pairs), 1)
        pair = pairs[0]
        self.assertEqual(pair["prs"], [410, 433])
        self.assertIn(371, pair["same_issues"])
        self.assertGreaterEqual(pair["file_overlap"], 0.15)
        self.assertTrue(any("same issue" in r for r in pair["reasons"]))

    def test_unrelated_pr_not_flagged(self):
        a, b, c = self._pair()
        pairs = mg.find_duplicates([a, c])
        self.assertEqual(pairs, [])


class AiDisclosureTests(unittest.TestCase):
    CFG = mg.parse_config("ai_disclosure:\n  required: true\n")

    def test_missing_disclosure_flagged(self):
        pr = make_pr(title="Add feature", body="Fixes #7. How I tested: unit tests.",
                     files=[F("x.py", 10, 0), F("tests/test_x.py", 5, 0)],
                     commits=["Add feature"])
        res = mg.score_pr(pr, self.CFG)
        ai = res["ai_disclosure"]
        self.assertTrue(ai["required"])
        self.assertFalse(ai["present"])
        self.assertFalse(ai["ok"])
        self.assertIn("mergegate:needs-ai-disclosure",
                      mg.suggested_labels(res, []))

    def test_disclosure_in_body_passes(self):
        pr = make_pr(
            title="Add feature",
            body=("Fixes #7. How I tested: unit tests.\n\n## AI Disclosure\n"
                  "Parts of this code were generated with Claude and reviewed by me."),
            files=[F("x.py", 10, 0), F("tests/test_x.py", 5, 0)],
            commits=["Add feature"])
        res = mg.score_pr(pr, self.CFG)
        self.assertTrue(res["ai_disclosure"]["present"])
        self.assertTrue(res["ai_disclosure"]["ok"])

    def test_disclosure_via_label_passes(self):
        pr = make_pr(title="Add feature", body="Fixes #7. Tested: yes.",
                     labels=["ai-generated"],
                     files=[F("x.py", 10, 0), F("tests/test_x.py", 5, 0)],
                     commits=["Add feature"])
        res = mg.score_pr(pr, self.CFG)
        self.assertTrue(res["ai_disclosure"]["present"])

    def test_not_required_by_default(self):
        pr = make_pr(title="t", body="", files=[], commits=[])
        res = mg.score_pr(pr, DEFAULT)
        self.assertFalse(res["ai_disclosure"]["required"])
        self.assertTrue(res["ai_disclosure"]["ok"])


class ConfigTests(unittest.TestCase):
    TEXT = (
        "thresholds:\n"
        "  warn: 40\n"
        "  fail: 80\n"
        "labels:\n"
        "  enabled: false\n"
        "ai_disclosure:\n"
        "  required: true\n"
        "  label: ai-assisted\n"
        "disabled_signals:\n"
        "  - no_linked_issue\n"
        "weights:\n"
        "  no_tests: 25\n"
    )

    def test_parse(self):
        cfg = mg.parse_config(self.TEXT)
        self.assertEqual(cfg["thresholds"]["warn"], 40)
        self.assertEqual(cfg["thresholds"]["fail"], 80)
        self.assertEqual(cfg["labels"]["enabled"], False)
        self.assertEqual(cfg["ai_disclosure"]["label"], "ai-assisted")
        self.assertEqual(cfg["disabled_signals"], ["no_linked_issue"])
        self.assertEqual(cfg["weights"]["no_tests"], 25)

    def test_quoted_thresholds_are_coerced(self):
        """A quoted number must not crash the score band.

        `warn: "35"` parsed to the string '35', and score_band compares it
        with `>=` against an int score: TypeError, and the action died
        before it could score anything.
        """
        for raw in ('thresholds:\n  warn: "35"\n',
                    "thresholds:\n  warn: '35'\n"):
            with self.subTest(raw=raw):
                cfg = mg.parse_config(raw)
                self.assertEqual(cfg["thresholds"]["warn"], 35)
                self.assertEqual(mg.score_band(50, cfg), "medium")
                self.assertEqual(mg.score_band(10, cfg), "low")
        cfg = mg.parse_config('thresholds:\n  fail: "80"\n')
        self.assertEqual(cfg["thresholds"]["fail"], 80)

    def test_unparseable_threshold_is_treated_as_unset(self):
        """A typo is not worth failing a PR over — fall back to the default."""
        cfg = mg.parse_config("thresholds:\n  warn: nonsense\n")
        self.assertIsNone(cfg["thresholds"]["warn"])
        self.assertEqual(mg.score_band(50, cfg), "medium")
        self.assertEqual(mg.score_band(10, cfg), "low")

    def test_inline_comment_after_an_int(self):
        cfg = mg.parse_config("thresholds:\n  warn: 35   # medium from here\n")
        self.assertEqual(cfg["thresholds"]["warn"], 35)
        self.assertEqual(mg.score_band(40, cfg), "medium")
        self.assertEqual(mg.score_band(10, cfg), "low")

    def test_inline_comment_after_a_bool(self):
        # "false # note" must not turn into a non-empty, truthy string
        cfg = mg.parse_config(
            "ai_disclosure:\n  required: false # not enforced for now\n"
            "labels:\n  enabled: true   # apply labels\n")
        self.assertIs(cfg["ai_disclosure"]["required"], False)
        self.assertIs(cfg["labels"]["enabled"], True)
        pr = make_pr(title="t", body="nothing about AI", files=[F("a.py")])
        res = mg.score_pr(pr, cfg)
        self.assertFalse(res["ai_disclosure"]["required"])
        self.assertTrue(res["ai_disclosure"]["ok"])

    def test_inline_comment_after_a_string_and_a_list_item(self):
        cfg = mg.parse_config(
            "ai_disclosure:\n  label: ai-assisted  # the label to look for\n"
            "disabled_signals:\n  - no_tests  # we never write tests here\n")
        self.assertEqual(cfg["ai_disclosure"]["label"], "ai-assisted")
        self.assertEqual(cfg["disabled_signals"], ["no_tests"])

    def test_hash_inside_quotes_or_without_a_space_is_kept(self):
        cfg = mg.parse_config(
            "ai_disclosure:\n  label: \"ai # generated\"  # a note\n"
            "disabled_signals:\n  - a#b\n  - 'c # d'\n")
        self.assertEqual(cfg["ai_disclosure"]["label"], "ai # generated")
        self.assertEqual(cfg["disabled_signals"], ["a#b", "c # d"])

    def test_loophalt_repo_config_with_comments(self):
        # the .mergegate.yml of loophalt/loophalt, whose comments broke the check
        text = '# MergeGate configuration for loophalt/loophalt.\n# MergeGate is Loophalt\'s sister project (PR triage: slop scoring,\n# duplicate/competing-PR detection, AI-policy enforcement):\n# https://github.com/loophalt/mergegate\n# Full reference: https://github.com/loophalt/mergegate/blob/main/docs/CONFIG.md\n\nthresholds:\n  warn: 35        # score >= warn -> check run is "neutral", band = medium\n                  # no fail threshold: the check never fails a PR\n\nlabels:\n  enabled: true   # apply mergegate:* labels suggested by the analysis\n\nai_disclosure:\n  required: false # not enforced for now\n  label: ai-generated\n'
        cfg = mg.parse_config(text)
        self.assertEqual(cfg["thresholds"]["warn"], 35)
        self.assertIsNone(cfg["thresholds"]["fail"])
        self.assertIs(cfg["ai_disclosure"]["required"], False)
        self.assertEqual(cfg["ai_disclosure"]["label"], "ai-generated")
        self.assertIs(cfg["labels"]["enabled"], True)
        self.assertEqual(mg.score_band(40, cfg), "medium")

    def test_disabled_signal_and_weight_override(self):
        cfg = mg.parse_config(self.TEXT)
        pr = make_pr(title="t", body="no refs here",
                     files=[F("a.py", 10, 0), F("b.py", 10, 0), F("c.py", 10, 0)],
                     commits=["specific commit message here"])
        res = mg.score_pr(pr, cfg)
        by_name = {s["name"]: s for s in res["signals"]}
        self.assertEqual(by_name["no_linked_issue"]["points"], 0)
        self.assertTrue(by_name["no_linked_issue"]["disabled"])
        self.assertEqual(by_name["no_tests"]["max"], 25)
        self.assertEqual(by_name["no_tests"]["points"], 25)

    def test_fail_threshold_conclusion(self):
        cfg = mg.parse_config(self.TEXT)
        fake = {"score": 85, "ai_disclosure": {"required": False, "present": False}}
        self.assertEqual(mg.check_conclusion(fake, cfg), "failure")
        fake2 = {"score": 50, "ai_disclosure": {"required": False, "present": False}}
        self.assertEqual(mg.check_conclusion(fake2, cfg), "neutral")
        fake3 = {"score": 5, "ai_disclosure": {"required": False, "present": False}}
        self.assertEqual(mg.check_conclusion(fake3, cfg), "success")


class CommentRenderTests(unittest.TestCase):
    def test_comment_contains_breakdown(self):
        pr = make_pr(title="Big update", body="This PR introduces stuff.",
                     assoc="FIRST_TIME_CONTRIBUTOR",
                     files=[F("src/a.py", 300, 0)], commits=["update"])
        res = mg.score_pr(pr, DEFAULT)
        text = mg.render_comment(res, [], DEFAULT)
        self.assertIn(mg.COMMENT_MARKER, text)
        self.assertIn("Slop score:", text)
        self.assertIn("no_tests", text)


if __name__ == "__main__":
    unittest.main()
