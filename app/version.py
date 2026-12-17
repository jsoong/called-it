"""What is deployed: commit SHA from the host's environment, release from the changelog (SPEC §2 `/version`)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from app.changelog import CHANGELOG_PATH, load_changelog

# Checked in order; Railway sets the first one. The autopilot compares it with the merged commit.
SHA_ENV_VARS = ("RAILWAY_GIT_COMMIT_SHA", "RENDER_GIT_COMMIT", "SOURCE_VERSION", "GIT_SHA")


def resolve_sha(env: Mapping[str, str]) -> str:
    """The deployed commit SHA from the first non-empty variable in `SHA_ENV_VARS`, else `"unknown"`."""
    for name in SHA_ENV_VARS:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return "unknown"


def resolve_version(changelog_path: Path = CHANGELOG_PATH) -> str:
    """The latest released version (newest changelog entry, e.g. `v2`), else `"dev"`.

    Railway builds don't include `.git`, so tags can't be read at runtime; every tagged milestone adds its
    changelog entry in the same merge, which makes the changelog the deployable record of the last tag.
    """
    try:
        entries = load_changelog(changelog_path)
    except (OSError, ValueError):
        return "dev"
    return entries[0].version if entries else "dev"
