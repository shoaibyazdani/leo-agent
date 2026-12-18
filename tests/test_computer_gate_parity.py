"""The ported safety gate is never laxer than the upstream pipeline.

The fixture is Freefall's own parity corpus (MIT, see THIRD_PARTY_NOTICES.md),
stored gzipped: over 20,000 texts, probes and fuzzed cases collected from
adversarial reviews. It is data, not code. The checks are the upstream
"never laxer" invariants:

* every text the old deny pipeline read as dangerous is still denied;
* every text the old Windows check denied is still denied, still asks, or is
  prose that only mentions the word ``start``.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

from leo.computer.gate import (
    DENY_TEXT,
    normalize_for_deny,
    normalize_for_deny_v1,
    prose_start,
    windows_asks,
    windows_deny,
    windows_deny_v1,
)

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "computer" / "gate_cases.json.gz"
)


def _corpus() -> set[str]:
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as fh:
        fx = json.load(fh)
    return {t[0] for k in ("texts", "probes") for t in fx[k]} | {
        t[0] for t in fx["fuzz"]["cases"]
    }


def test_the_corpus_is_the_upstream_one():
    assert len(_corpus()) > 20_000


def test_the_deny_check_is_never_laxer_than_the_old_reading():
    laxer = [
        t
        for t in sorted(_corpus())
        if DENY_TEXT.search(normalize_for_deny_v1(t))
        and not DENY_TEXT.search(normalize_for_deny(t))
    ]
    assert not laxer, laxer[:20]


def test_the_windows_check_is_never_laxer_except_reviewed_cases():
    laxer = [
        t
        for t in sorted(_corpus())
        if windows_deny_v1(t)
        and not windows_deny(t)
        and not windows_asks(t)
        and not prose_start(t)
    ]
    assert not laxer, laxer[:20]


def test_the_old_reading_is_kept_as_it_was():
    assert (
        normalize_for_deny_v1("$'\\x73'udo $'\\163h' su$'\\0x'do $'a b'")
        == "sudo sh sudo $'a b'"
    )
    assert normalize_for_deny("$'\\x73'udo ls").startswith("sudo ls")


def test_a_self_launch_of_leo_asks_and_a_checked_off_one_is_denied():
    from leo.computer.gate import starts_leo_agent

    assert starts_leo_agent("leo run --live --yes-live task") == "deny"
    assert starts_leo_agent("leo serve") == "confirm"
    assert starts_leo_agent("python -m leo.cli run x") == "confirm"
    assert starts_leo_agent("fr''eefall run --live --yes-live") is None
    assert starts_leo_agent("echo hello") is None


DECOYS = Path(__file__).resolve().parent / "fixtures" / "computer" / "decoys.json"


def test_a_decoy_quote_before_case_esac_or_dollar_paren_hides_no_command():
    """The reviewer's decoy shapes: a decoy quote ('a$', "$'", $"$'") before an
    argument case or esac, or a $(( that bash reads as $( ( ... ), then a
    spelling only the reader decodes (su$'\\0 x'do), to run sudo, a recursive
    delete of the root or a fetch piped to sh. All 93 must be denied."""
    from leo.computer.commands import Command
    from leo.computer.gate import SafetyGate

    decoys = json.loads(DECOYS.read_text(encoding="utf-8"))
    assert len(decoys) >= 90
    bad = []
    for text, family in decoys:
        verdict = SafetyGate(platform="macos").rule_check(
            Command("type", {"text": text}, raw="")
        )
        if verdict is None or verdict.action != "deny":
            bad.append((family, text[:80], verdict))
    assert not bad, bad[:10]
