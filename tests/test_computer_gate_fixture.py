"""The ported gate replays Freefall's recorded rule cases.

The fixture's ``cases`` are (platform, command, held keys) triples recorded
from the upstream gate, with the verdict it returned, whether the risk check
was needed (mode ``mutating`` and ``off``) and the verdict with confirmations
off. This suite replays every case against the LEO port in one pass: the
cases are 12,000 records of data, not 12,000 separately named tests.

The upstream project's self-launch rule is about *its own* agent binary,
``freefall``; LEO renames that rule to ``leo`` (see ``THIRD_PARTY_NOTICES.md``).
Cases whose text names the upstream binary are therefore skipped here, and
``test_a_self_launch_of_leo_asks_and_a_checked_off_one_is_denied`` in
``test_computer_gate_parity.py`` covers the renamed rule.

The held-key state is the one the upstream generator fed its gate: the keys
already held (``g``) plus the keys this line holds (``h``).
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

from leo.computer.commands import Command
from leo.computer.gate import (
    DENY_TEXT,
    SafetyGate,
    Verdict,
    normalize_for_deny,
    windows_deny,
)

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "computer" / "gate_cases.json.gz"
)
OFF_REASON = "risk 0.90 >= 0.5"


def _cases() -> list[dict]:
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as fh:
        fixture = json.load(fh)
    return [
        c
        for c in fixture["cases"]
        if "freefall" not in json.dumps(c).lower()
        and "fr''eefall" not in json.dumps(c).lower()
    ]


def _command(c: dict) -> Command:
    args = {k: c[k] for k in ("keys", "key", "modifier", "text") if k in c}
    return Command(c["verb"], args, raw="")


def test_the_deny_templates_are_never_laxer_over_the_code_point_sweep():
    """Every code point of the fixture's domain, in each deny template.

    The recorded bit for each point is the upstream answer (Unicode 15.1).
    This interpreter may have a different Unicode database (15.0 here), so a
    stricter difference is allowed; a laxer one never is.
    """
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as fh:
        fixture = json.load(fh)
    chars = [chr(c) for a, b in fixture["domain"] for c in range(a, b + 1)]
    assert len(chars) > 10_000
    laxer: list[str] = []
    for sweep in fixture["sweeps"]:
        bits = [int(c, 16) for c in sweep["deny"]]
        for i, ch in enumerate(chars):
            text = sweep["template"].replace("{}", ch)
            want = bool(bits[i // 4] >> (i % 4) & 1)
            got = (
                windows_deny(text)
                if sweep["windows"]
                else bool(DENY_TEXT.search(normalize_for_deny(text)))
            )
            if want and not got:
                laxer.append(repr(text))
    assert not laxer, laxer[:20]


def test_every_recorded_rule_case_matches():
    cases = _cases()
    assert len(cases) > 10_000
    failures: list[str] = []
    for case in cases:
        held = case.get("h") or []
        gate = SafetyGate(platform=case["p"])
        gate.held = set(case.get("g") or []) | set(held)
        cmd = _command(case["c"])

        verdict = gate.rule_check(cmd, held)
        got = (verdict.action, verdict.reason) if verdict else None
        want = tuple(case["v"]) if case.get("v") else None
        if got != want:
            failures.append(f"rule {case['p']} {case['c']}: want {want}, got {got}")

        if int(gate.needs_risk_check(cmd, held)) != case["r"]:
            failures.append(f"risk check {case['p']} {case['c']}")
        gate.mode = "off"
        if int(gate.needs_risk_check(cmd, held)) != case["o"]:
            failures.append(f"risk check off {case['p']} {case['c']}")
        gate.mode = "mutating"

        gate.confirmations = False
        off = gate.ordered_verdict(cmd, Verdict("confirm", OFF_REASON))
        got_off = (off.action, off.reason)
        want_off = (
            ("confirm", case["x"])
            if case.get("x")
            else ("allow", f"{OFF_REASON} (confirmations off)")
        )
        if got_off != want_off:
            failures.append(
                f"confirmations off {case['p']} {case['c']}: want {want_off}, got {got_off}"
            )
    assert not failures, "\n".join(failures[:20])
