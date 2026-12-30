"""The user guide linked from the README documents every setting and the captcha solver's /health fields (review 2026-12-17: they were missing)."""

from __future__ import annotations

from pathlib import Path

import pytest

from qwen_proxy.captcha import CaptchaState
from qwen_proxy.settings import SETTINGS

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
GUIDE = (ROOT / "docs" / "GUIDE.md").read_text(encoding="utf-8")
SPEC = (ROOT / "docs" / "SPEC.md").read_text(encoding="utf-8")


def test_readme_links_to_the_user_guide():
    assert "](docs/GUIDE.md)" in README


@pytest.mark.parametrize("key", [s.key for s in SETTINGS])
def test_every_setting_has_a_row_in_the_guide_table(key):
    assert f"| `{key}` |" in GUIDE


def test_the_solver_fields_of_health_are_documented():
    fields = CaptchaState().snapshot()["solver"]
    assert all(f"`{name}`" in GUIDE for name in fields), [n for n in fields if f"`{n}`" not in GUIDE]
    assert "captcha.solver" in GUIDE and "`{" + ", ".join(fields) + "}`" in SPEC


def test_no_doc_says_captchas_are_never_solved():
    assert "never solves" not in README.lower()
    assert "never solves" not in GUIDE.lower() and "NEVER solved" not in SPEC
