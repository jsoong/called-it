"""`data/changelog.yaml` parsing (PROG-1)."""

from __future__ import annotations

import pytest

from app.changelog import CHANGELOG_PATH, load_changelog, parse_changelog


def test_committed_changelog_loads() -> None:
    entries = load_changelog(CHANGELOG_PATH)
    assert isinstance(entries, list)
    for entry in entries:
        assert entry.version and entry.date and entry.title
        assert all(change.source for change in entry.changes), "every change names its source (PROG-3)"


def test_sorted_newest_first_and_ties_keep_later_entry_first() -> None:
    text = """
- {version: v1, date: "2026-12-17 09:30 ET", title: A}
- {version: v3, date: "2026-12-19 12:00 ET", title: C}
- {version: v2, date: "2026-12-18 10:40 ET", title: B}
- {version: v2b, date: "2026-12-18 10:40 ET", title: B2}
"""
    assert [e.version for e in parse_changelog(text)] == ["v3", "v2b", "v2", "v1"]


def test_tag_url_placeholder_substitution() -> None:
    text = '- {version: v1, date: "2026-12-17", title: A, tag_url: "<GITHUB_REPO_URL>/tree/v1"}'
    assert parse_changelog(text, "https://github.com/o/r/")[0].tag_url == "https://github.com/o/r/tree/v1"
    assert parse_changelog(text, None)[0].tag_url is None


@pytest.mark.parametrize("bad", ["{version: v1}", "- {version: v1, title: A}", "- just a string"])
def test_malformed_changelog_raises(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_changelog(bad)


def test_empty_changelog() -> None:
    assert parse_changelog("") == [] and parse_changelog("[]") == []
