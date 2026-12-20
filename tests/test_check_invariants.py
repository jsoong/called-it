"""`scripts/check_invariants.py` (SPEC §9): catches real problems, never false-triggers on slugs or timestamps.

Secret-shaped strings and phone numbers are built programmatically so this file never contains a literal one.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_invariants", REPO / "scripts" / "check_invariants.py")
assert _spec and _spec.loader
ci = importlib.util.module_from_spec(_spec)
sys.modules["check_invariants"] = ci
_spec.loader.exec_module(ci)

SLUG = "task-t07-live-slate-questions"
UNIX_TS = "1766000000"
FAKE_PHONE = "+1" + "555" + "1234567"
FAKE_PHONE_DASHED = "(555) " + "123" + "-4567"
FAKE_PHONE_DOTTED = ".".join(["555", "123", "4567"])
FAKE_PHONE_DIGITS = FAKE_PHONE[2:]
SECRET_SHAPES = {
    "whsec": "whsec_" + "Ab3+/=" * 4,
    "sk": "sk-" + "a1B2_c3-" * 3,
    "bearer": "Bearer " + "eyJ0eXAi.Q" * 4,
    "private key": "-----BEGIN " + "RSA PRIVATE KEY-----",
}


def make_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def scan(root: Path, env_secrets: dict[str, str] | None = None) -> list:
    findings, _ = ci.run(root, use_git=False, env_secrets=env_secrets if env_secrets is not None else {})
    return findings


def checks(findings: list) -> list[str]:
    return [f.check for f in findings]


def test_slug_and_unix_timestamp_pass_cleanly(tmp_path: Path) -> None:
    make_repo(tmp_path, {
        "docs/PROGRESS.md": f"Worktree {SLUG}; branch worktree-{SLUG}\n",
        "app/templates/page.html": f"<p>{SLUG}</p>\n",
        "app/channels/web.py": f'BRANCH = "{SLUG}"  # risk-assessment-for-the-launch-day-checklist\n',
        "tests/fixtures/iem/cli.json": f'{{"valid": {UNIX_TS}, "ts": [{UNIX_TS}, 1766003600], "high": 41}}\n',
        "data/replay/blind_replay_v1.json": f'{{"fetched": {UNIX_TS}, "date": "2026-12-14"}}\n',
        "README.md": "A better forecast, between you and the models.\n",
    })
    assert scan(tmp_path) == []


@pytest.mark.parametrize("kind", sorted(SECRET_SHAPES))
def test_real_secret_shapes_fail(tmp_path: Path, kind: str) -> None:
    value = SECRET_SHAPES[kind]
    make_repo(tmp_path, {"app/services/client.py": f'HEADER = "{value}"\n'})
    findings = scan(tmp_path)
    assert checks(findings) == ["secret"]
    assert findings[0].path == "app/services/client.py" and findings[0].line == 1
    assert value not in str(findings[0])


def test_more_provider_token_shapes_fail(tmp_path: Path) -> None:
    tokens = ["ghp_" + "A1b2" * 9, "AKIA" + "ABCD1234EFGH5678", "xoxb-" + "1234-5678-abcdEFGH",
              "https://discord.com/api/webhooks/" + "123456789" + "/" + "aB3_-" * 6]
    make_repo(tmp_path, {"docs/notes.md": "\n".join(tokens) + "\n"})
    assert [f.line for f in scan(tmp_path)] == [1, 2, 3, 4]


def test_secret_skip_list_and_autopilot_are_not_scanned(tmp_path: Path) -> None:
    value = SECRET_SHAPES["whsec"]
    make_repo(tmp_path, {
        ".env.example": f"LINQ_WEBHOOK_SECRET={value}\n",
        "SPEC.md": f"Example: {value}\n",
        "CLAUDE.md": f"{value}\n",
        "autopilot/autopilot.py": f'X = "{value}"\n',
        ".claude/settings.json": f'{{"x": "{value}"}}\n',
    })
    assert scan(tmp_path) == []


def test_phone_numbers_fail_without_printing_them(tmp_path: Path) -> None:
    make_repo(tmp_path, {
        "data/replay/items.json": f'{{"contact": "{FAKE_PHONE}"}}\n',
        "app/templates/x.html": f"<p>Call {FAKE_PHONE_DASHED}</p>\n",
        "tests/fixtures/linq/inbound.json": f'{{"from": "{FAKE_PHONE_DOTTED}"}}\n',
    })
    findings = scan(tmp_path)
    assert sorted((f.path, f.check) for f in findings) == [
        ("app/templates/x.html", "phone"), ("data/replay/items.json", "phone"), ("tests/fixtures/linq/inbound.json", "phone"),
    ]
    rendered = "\n".join(map(str, findings))
    assert FAKE_PHONE_DIGITS not in rendered and FAKE_PHONE_DASHED[-8:] not in rendered


def test_phone_scan_only_covers_public_and_fixture_paths(tmp_path: Path) -> None:
    make_repo(tmp_path, {"tests/test_bot.py": f'PHONE = "{FAKE_PHONE}"\n', "app/core/x.py": f"# {FAKE_PHONE}\n"})
    assert scan(tmp_path) == []


def test_bare_ten_digit_numbers_are_not_phones(tmp_path: Path) -> None:
    make_repo(tmp_path, {"tests/fixtures/nws/obs.json": f'[{UNIX_TS}, {FAKE_PHONE_DIGITS}, "2026-12-17T13:51:00+00:00"]\n'})
    assert scan(tmp_path) == []


def test_banned_words_in_user_facing_copy_fail(tmp_path: Path) -> None:
    make_repo(tmp_path, {
        "app/templates/live.html": "<p>Place your bet</p>\n<p>Better luck tomorrow</p>\n",
        "app/channels/linq/messages.py": 'REPLY = "What are the Odds?"\n',
        "data/changelog.yaml": "- what: no wagering\n",
        "README.md": "Fine copy.\nWAGER here\n",
    })
    found = sorted((f.path, f.line) for f in scan(tmp_path) if f.check == "banned-words")
    assert found == [("README.md", 2), ("app/channels/linq/messages.py", 1),
                     ("app/templates/live.html", 1), ("data/changelog.yaml", 1)]


def test_banned_words_outside_user_facing_files_are_ignored(tmp_path: Path) -> None:
    make_repo(tmp_path, {"app/core/reference.py": "# log odds are not used here\n", "docs/DECISIONS.md": "no bets\n"})
    assert scan(tmp_path) == []


def test_env_secret_values_are_found_by_key_name_only(tmp_path: Path) -> None:
    api_key = "lq_" + "Zx81Qp" * 4
    salt = "s4lt" * 5
    make_repo(tmp_path, {
        ".env": f"LINQ_API_KEY={api_key}\nPHONE_HASH_SALT='{salt}'\nAPP_ENV=production\nADMIN_TOKEN=short\n"
                "NEBIUS_BASE_URL=https://api.tokenfactory.nebius.com/v1/\n",
        ".env.example": "LINQ_API_KEY=\nNEBIUS_BASE_URL=https://api.tokenfactory.nebius.com/v1/\n",
        "app/config.py": 'BASE = "https://api.tokenfactory.nebius.com/v1/"\nAPP_ENV = "production"\n',
        "docs/api-notes/linq.md": f"Used key {api_key} in a call\n",
    })
    secrets = ci.env_secret_values(tmp_path)
    assert set(secrets) == {"LINQ_API_KEY", "PHONE_HASH_SALT"}
    findings, _ = ci.run(tmp_path, use_git=False)
    assert [(f.path, f.check) for f in findings] == [("docs/api-notes/linq.md", "env-secret")]
    assert "LINQ_API_KEY" in str(findings[0]) and api_key not in str(findings[0])


def test_core_purity(tmp_path: Path) -> None:
    make_repo(tmp_path, {
        "app/core/bad.py": (
            "import httpx\n"
            "from datetime import datetime\n"
            "from app.services import play\n"
            "from ..db import SessionLocal\n"
            "def f():\n"
            "    open('x.txt')\n"
            "    return datetime.now()\n"
        ),
        "app/core/good.py": (
            '"""Pure. Callers pass `now` instead of calling datetime.now() or opening files."""\n'
            "import math\n"
            "from datetime import UTC, datetime\n"
            "from app.core.thresholds import pick\n"
            "def g(now: datetime) -> float:\n"
            "    return math.erf(now.replace(tzinfo=UTC).hour)\n"
        ),
    })
    found = sorted((f.path, f.line) for f in scan(tmp_path))
    assert found == [("app/core/bad.py", n) for n in (1, 3, 4, 6, 7)]


def test_no_llm_on_parse_settle_score_reveal_paths(tmp_path: Path) -> None:
    make_repo(tmp_path, {
        "app/services/play.py": "from app.services import models_llm\n",
        "app/services/settlement.py": "from app.services.models_llm import ask\nimport openai\n",
        "app/services/slate.py": "from app.services import models_llm\n",  # allowed: not a parse/settle/reveal path
    })
    found = sorted((f.path, f.line, f.check) for f in scan(tmp_path))
    assert found == [("app/services/play.py", 1, "no-llm"), ("app/services/settlement.py", 1, "no-llm"),
                     ("app/services/settlement.py", 2, "no-llm")]


def test_syntax_error_in_checked_python_is_reported(tmp_path: Path) -> None:
    make_repo(tmp_path, {"app/core/broken.py": "def (:\n"})
    assert checks(scan(tmp_path)) == ["parse"]


def test_binary_files_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "blob.bin").write_bytes(b"\0\x01" + FAKE_PHONE.encode())
    assert scan(tmp_path) == []


def test_main_exit_codes_and_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_repo(tmp_path, {"README.md": "Called It\n"})
    assert ci.main(["--root", str(tmp_path), "--no-git"]) == 0
    assert "OK" in capsys.readouterr().out
    make_repo(tmp_path, {"app/templates/a.html": "<p>odds</p>\n"})
    assert ci.main(["--root", str(tmp_path), "--no-git"]) == 1
    assert "app/templates/a.html:1: [banned-words]" in capsys.readouterr().out


# --- T22 additions ------------------------------------------------------------------------------------------------------
def test_banned_words_in_app_string_literals_fail_but_comments_and_docstrings_pass(tmp_path: Path) -> None:
    make_repo(tmp_path, {
        "app/services/share.py": (
            '"""Never says odds in copy."""\n'
            "# log odds are not used\n"
            "def line():\n"
            '    """Docstring: no bets."""\n'
            '    return "Place your bet"\n'
        ),
        "app/core/wording.py": 'BANNED = ("bet", "odds", "wager")\n',  # the filter's own word list
        "app/core/nickname.py": '_BLOCKED = ("odds",)\n',
    })
    assert [(f.path, f.line, f.check) for f in scan(tmp_path)] == [("app/services/share.py", 5, "banned-words")]


def test_phone_scan_covers_docs_readme_and_string_literals_in_app_code_and_scripts(tmp_path: Path) -> None:
    make_repo(tmp_path, {
        "README.md": f"Text {FAKE_PHONE_DASHED} to play\n",
        "docs/PROGRESS.md": f"Tested with {FAKE_PHONE}\n",
        ".env.example": f"LINQ_PHONE_NUMBER={FAKE_PHONE}\n",
        "app/services/notify.py": f'TO = "{FAKE_PHONE_DOTTED}"\n# {FAKE_PHONE} in a comment is not shipped\n',
        "scripts/tool.py": f'print("{FAKE_PHONE}")\n',
        "SPEC.md": f"pattern example {FAKE_PHONE}\n",  # documents the pattern
        "tests/test_bot.py": f'PHONE = "{FAKE_PHONE}"\n',  # test code builds fake numbers
    })
    assert sorted((f.path, f.line) for f in scan(tmp_path) if f.check == "phone") == [
        (".env.example", 1), ("README.md", 1), ("app/services/notify.py", 1), ("docs/PROGRESS.md", 1),
        ("scripts/tool.py", 1)]


def test_secret_and_pii_values_in_print_or_log_calls_fail(tmp_path: Path) -> None:
    make_repo(tmp_path, {
        "app/channels/linq/client.py": (
            "import logging\n"
            "log = logging.getLogger(__name__)\n"
            "def f(settings, handle, chat_id, token):\n"
            "    log.info('key %s', settings.linq_api_key.get_secret_value())\n"
            "    log.warning(f'from {handle}')\n"
            "    print(token)\n"
            "    log.info('chat %s', chat_id)\n"
            "    log.info('key is %s', 'set' if settings.linq_api_key else 'unset')\n"  # strict: names the secret
            "    log.info('message %s from player %s', 12, 34)\n"
        ),
        "scripts/build.py": "def g(settings):\n    print('db', settings.database_url)\n",
    })
    found = sorted((f.path, f.line, f.check) for f in scan(tmp_path))
    assert found == [
        ("app/channels/linq/client.py", 4, "secret-log"), ("app/channels/linq/client.py", 5, "pii-log"),
        ("app/channels/linq/client.py", 6, "secret-log"), ("app/channels/linq/client.py", 7, "pii-log"),
        ("app/channels/linq/client.py", 8, "secret-log"), ("scripts/build.py", 2, "secret-log"),
    ]
    line4 = next(f for f in scan(tmp_path) if f.line == 4)
    assert "get_secret_value, linq_api_key" in line4.message


def test_pii_columns_in_models_fail_and_phone_hash_passes(tmp_path: Path) -> None:
    make_repo(tmp_path, {"app/models.py": (
        "class Player(Base):\n"
        "    phone_hash: Mapped[str | None]\n"
        "    linq_chat_id: Mapped[str | None]\n"
        "    phone_number: Mapped[str | None]\n"
        "    email: Mapped[str | None]\n"
    )})
    assert [(f.line, f.check) for f in scan(tmp_path)] == [(4, "pii-column"), (5, "pii-column")]


def test_env_and_database_files_must_not_be_tracked(tmp_path: Path) -> None:
    make_repo(tmp_path, {".env.example": "APP_ENV=dev\n", "deploy/.env.production": "APP_ENV=prod\n",
                         "local.db.bak": "x\n", "data/scratch.sqlite": "x\n"})
    found = sorted((f.path, f.check) for f in scan(tmp_path))
    assert found == [("data/scratch.sqlite", "env-file"), ("deploy/.env.production", "env-file")]


def test_the_real_repo_tracks_no_env_or_database_file() -> None:
    assert ci.scan_env_files(ci.list_files(REPO)) == []


def test_page_scan_flags_leaks_missing_banners_and_attribution() -> None:
    secret = "lq_" + "Zx81Qp" * 4
    bad = (f"<p>Even odds today</p><p>{FAKE_PHONE_DASHED}</p><p>{SECRET_SHAPES['sk']}</p><p>{secret}</p>"
           f"<p>{ci.CANARY_CHAT_ID}</p><p>{ci.CANARY_PHONE_HASH}</p>")
    found = ci.scan_page("/live", 200, bad, {"LINQ_API_KEY": secret})
    messages = " | ".join(f.message for f in found)
    for expected in ("[banned-words]", "[phone]", "[secret]", "[env-secret]", "chat id", "phone hash",
                     "no LIVE banner"):
        assert expected in messages, expected
    assert secret not in messages and FAKE_PHONE_DASHED not in messages
    assert [f.message for f in ci.scan_page("/about", 200, "<p>About</p>", {})] == [
        f"missing data attribution: {label}" for label, _ in ci.ATTRIBUTION]
    assert [f.message for f in ci.scan_page("/proof", 500, "Internal error", {})] == [
        "public page answered HTTP 500, expected 200", "server error HTTP 500"]
    assert ci.scan_page("/", 200, '<span class="banner-tag">REPLAY</span> Better luck', {}) == []
    assert ci.scan_page("/admin/jobs", 401, "unauthorized", {}) == []


def test_pages_are_rendered_from_the_real_app_and_scan_clean() -> None:
    pages = {route: (status, text) for route, status, text in ci.render_pages(REPO)}
    assert set(ci.PAGES_MUST_LOAD) <= set(pages)
    assert not any(route.startswith("/admin") for route in pages)
    assert ">REPLAY<" in pages["/"][1] and ">LIVE<" in pages["/live"][1]
    assert ci.scan_pages(REPO, {}) == []


def test_pages_check_runs_only_for_an_app_and_can_be_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(ci, "scan_pages", lambda root, env: calls.append(root) or [])
    make_repo(tmp_path, {"README.md": "Called It\n"})
    ci.run(tmp_path, use_git=False, env_secrets={})
    assert calls == []  # no app/main.py
    make_repo(tmp_path, {"app/main.py": "app = None\n"})
    ci.run(tmp_path, use_git=False, env_secrets={}, pages=False)
    assert calls == []
    ci.run(tmp_path, use_git=False, env_secrets={})
    assert calls == [tmp_path]


def test_a_page_check_that_cannot_run_is_a_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(root: Path) -> list:
        raise ImportError("no module named fastapi")

    monkeypatch.setattr(ci, "render_pages", broken)
    found = ci.scan_pages(tmp_path, {})
    assert [f.check for f in found] == ["pages"] and "could not build" in found[0].message
