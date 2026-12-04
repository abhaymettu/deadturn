"""The claims lock: every DESIGN claim has a test naming its ID, and docs/CLAIMS.md is current."""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import claims  # noqa: E402


def test_every_design_claim_has_a_test():
    have = claims.tests_by_claim()
    ids = [c for c, _ in claims.design_claims()]
    assert len(ids) >= 60
    missing = [c for c in ids if c not in have]
    # C54 and C55 belong to the deadturn-t3 plugin repository
    assert missing == ["C54", "C55"], missing


def test_claims_md_is_current():
    path = os.path.join(ROOT, "docs", "CLAIMS.md")
    assert open(path, encoding="utf-8").read() == claims.render()


def test_readme_claim_count_matches_the_design():
    import re as _re
    n = len(claims.design_claims())
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    assert _re.search(rf"The {n} claims in `DESIGN.md`", text), n
