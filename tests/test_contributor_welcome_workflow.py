import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github" / "workflows" / "contributor-welcome.yml"
).read_text(encoding="utf-8")


def test_first_merged_pr_gets_contributor_list_line():
    assert "mergedCount <= 1" in WORKFLOW
    assert "You are now in the contributors list for LEO." in WORKFLOW


def test_returning_contributor_gets_count_aware_message():
    assert "returningLines" in WORKFLOW
    assert "merged PR" in WORKFLOW
    # The contributor-list line must not be unconditional: it appears
    # exactly once, inside the first-merge branch.
    assert WORKFLOW.count("You are now in the contributors list") == 1


def test_merged_count_is_as_of_this_prs_merge_not_scan_time():
    # Count from the pulls list, not the search index (index lag can
    # miss a just-merged PR), and only merges at or before this PR's
    # merged_at, so two merges in one scan get distinct ordinals.
    assert "search.issuesAndPullRequests" not in WORKFLOW
    assert "mergedAtByAuthor" in WORKFLOW
    assert "t <= thisMerge" in WORKFLOW


def test_returning_lines_omit_at_mention():
    start = WORKFLOW.index("const returningLines = [")
    end = WORKFLOW.index("];", start)
    block = WORKFLOW[start:end]
    assert "@" not in block
    assert "MILESTONES" in WORKFLOW
    assert "isMilestone" in WORKFLOW


def test_comment_body_mentions_only_on_first_pr_and_milestones():
    data = yaml.safe_load(WORKFLOW)
    script = data["jobs"]["welcome"]["steps"][0]["with"]["script"]
    start = script.index("const MILESTONES =")
    end = script.index("// Per-author merged-at timestamps")
    helper_js = script[start:end]

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available for workflow JS dry-run")

    harness = (
        helper_js
        + """
const author = 'octocat';
const repoUrl = 'https://github.com/shoaibyazdani/leo-agent';
const results = {
  welcome: buildCommentBody({ isWelcome: true, mergedCount: 1, author, repoUrl, marker: '<!-- leo-welcome -->' }),
  firstMerge: buildCommentBody({ isWelcome: false, mergedCount: 1, author, repoUrl, marker: '<!-- leo-merged-thanks -->' }),
  returning: [2, 3, 4, 6, 7, 11, 24].map((n) => ({
    n,
    body: buildCommentBody({ isWelcome: false, mergedCount: n, author, repoUrl, marker: '<!-- leo-merged-thanks -->' }),
  })),
  milestones: [5, 10, 25, 50, 100, 150].map((n) => ({
    n,
    body: buildCommentBody({ isWelcome: false, mergedCount: n, author, repoUrl, marker: '<!-- leo-merged-thanks -->' }),
  })),
};
console.log(JSON.stringify(results));
"""
    )
    proc = subprocess.run([node, "-e", harness], check=True, capture_output=True, text=True, encoding="utf-8")
    out = json.loads(proc.stdout)

    assert "@octocat" in out["welcome"]
    assert "@octocat" in out["firstMerge"]
    assert "You are now in the contributors list for LEO." in out["firstMerge"]

    for item in out["returning"]:
        assert "@octocat" not in item["body"], f"unexpected mention for mergedCount={item['n']}"
        assert "merged PR" in item["body"]

    for item in out["milestones"]:
        assert "@octocat" in item["body"], f"expected mention for milestone mergedCount={item['n']}"
        assert "Milestone:" in item["body"]
