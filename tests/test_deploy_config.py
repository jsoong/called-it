"""Railway deploy files agree with each other and with SPEC §2/§8.6 (one worker, one replica, /healthz)."""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
START = "uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1"


def test_procfile_and_railway_start_the_same_single_worker_app() -> None:
    procfile = (REPO / "Procfile").read_text(encoding="utf-8").strip()
    assert procfile == f"web: {START}"
    deploy = json.loads((REPO / "railway.json").read_text(encoding="utf-8"))["deploy"]
    assert deploy["startCommand"] == START
    assert deploy["healthcheckPath"] == "/healthz"
    assert deploy["numReplicas"] == 1
    assert deploy["restartPolicyType"] == "ON_FAILURE"


def test_python_version_pinned_to_312() -> None:
    assert (REPO / ".python-version").read_text(encoding="utf-8").strip() == "3.12"


def test_runtime_requirements_cover_spec_stack() -> None:
    names = {
        re.split(r"[\[<>=! ]", line.strip(), maxsplit=1)[0].lower()
        for line in (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    for package in ("fastapi", "uvicorn", "jinja2", "sqlalchemy", "psycopg", "httpx", "pydantic-settings",
                    "apscheduler", "python-multipart", "pyyaml", "segno", "tzdata"):
        assert package in names, package
