"""Files of the repository that no other test runs."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "localtuya"


@pytest.mark.parametrize(
    "name,phrase",
    [
        ("strings.json", "whoever runs the key service"),
        ("translations/en.json", "whoever runs the key service"),
        ("translations/zh-Hant.json", "金鑰服務的管理者"),
    ],
)
def test_a_lasting_upstream_error_says_whom_to_contact(name, phrase):
    """A used-up quota or an expired plan does not pass by itself."""
    texts = json.loads((INTEGRATION / name).read_text(encoding="utf-8"))
    for flow in ("config", "options"):
        assert phrase in texts[flow]["error"]["upstream_error"]


def test_no_other_translation_has_an_upstream_error_text():
    holders = {
        path.name
        for path in (INTEGRATION / "translations").glob("*.json")
        if '"upstream_error"' in path.read_text(encoding="utf-8")
    }
    assert holders == {"en.json", "zh-Hant.json"}


def test_the_installer_page_tag_answers_the_first_tap():
    """WebKit selects a `user-select: all` element on one tap only if it has a
    click handler. No WebKit here: this checks that the handler stays."""
    page = (ROOT / "installer-page" / "index.html").read_text(encoding="utf-8")
    span = re.search(r"el\('span', \{ 'class': 'bigtag'.*?\}", page, re.S)
    assert "onclick: ''" in span.group(0)


def test_ci_hashes_files_that_exist():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    hashed = re.findall(r"hashFiles\('([^']+)'\)", workflow)
    assert hashed and all((ROOT / name).is_file() for name in hashed), hashed
