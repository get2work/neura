"""The user guide linked from the README documents every setting and the captcha's /health fields (review 2026-12-17: they were missing)."""

from __future__ import annotations

from pathlib import Path

import pytest

from qwen_proxy.captcha import CaptchaState
from qwen_proxy.settings import SETTINGS, SPECS_BY_KEY

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
GUIDE = (ROOT / "docs" / "GUIDE.md").read_text(encoding="utf-8")
SPEC = (ROOT / "docs" / "SPEC.md").read_text(encoding="utf-8")


def test_readme_links_to_the_user_guide():
    assert "](docs/GUIDE.md)" in README


@pytest.mark.parametrize("key", [s.key for s in SETTINGS])
def test_every_setting_has_a_row_in_the_guide_table(key):
    assert f"| `{key}` |" in GUIDE


def test_the_captcha_fields_of_health_are_documented():
    fields = CaptchaState().snapshot()
    assert "`{" + ", ".join(fields) + "}`" in SPEC
    assert "`captcha.handed_to_human`" in GUIDE


def test_the_docs_say_who_solves_a_captcha_and_that_mouse_movement_is_simulated():
    accounts = (ROOT / "docs" / "ACCOUNTS.md").read_text(encoding="utf-8")
    assert all("person solves every captcha" in text.lower() for text in (GUIDE, SPEC, accounts))
    row = next(line for line in GUIDE.splitlines() if line.startswith("| `QWEN_PROXY_ACTIVITY` |"))
    assert "Simulated mouse movements" in row and "anti-bot check sees activity" in row and "`0` = off" in row and "Qwen's terms" in row
    told = SPECS_BY_KEY["QWEN_PROXY_ACTIVITY"].help
    assert all(text in told for text in ("Simulates mouse movement", "anti-bot check sees activity", "0 = off", "Qwen's terms"))
