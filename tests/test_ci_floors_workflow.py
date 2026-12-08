"""CI runs the suite at the dependency floors `pyproject.toml` declares.

The floors job resolves the lowest versions `pyproject.toml` allows, installs
them over the locked environment, runs pytest and then fails if anything moved
them back. The workflow file is read, not run.
"""

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

CI = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
INSTALL = "uv pip install -r floors.txt"


def _jobs() -> dict:
    return yaml.safe_load(CI.read_text())["jobs"]


def _runs(job: dict) -> list[str]:
    return [step.get("run", "") for step in job["steps"]]


def _after_install(job: dict) -> list[str]:
    runs = _runs(job)
    [at] = [i for i, run in enumerate(runs) if INSTALL in run]
    return runs[at + 1 :]


def test_the_floors_job_installs_the_lowest_resolution_then_runs_pytest():
    job = _jobs()["test-python-floors"]
    assert job["name"] == "Python tests (dependency floors)"
    assert "if" not in job
    assert "strategy" not in job
    [install] = [run for run in _runs(job) if INSTALL in run]
    # The fastapi and litestar extras' floors are part of what the suite runs at.
    assert (
        "uv pip compile --resolution lowest-direct --extra fastapi --extra litestar "
        "pyproject.toml -o floors.txt"
    ) in install
    assert any("pytest" in run for run in _after_install(job))


def test_after_the_floors_install_nothing_syncs_back_to_the_lock():
    job = _jobs()["test-python-floors"]
    later = _after_install(job)
    for run in later:
        for line in run.splitlines():
            if "uv run" in line:
                assert "uv run --no-sync" in line, line
    # A test that spawns `uv run` would sync too, so pytest runs with UV_NO_SYNC.
    [pytest_step] = [step for step in job["steps"] if "pytest" in step.get("run", "")]
    assert pytest_step["env"]["UV_NO_SYNC"] == "1"
    last = later[-1]
    assert "floors.txt" in last
    assert "uv pip freeze" in last
    assert "exit 1" in last


def test_the_floors_job_names_no_python_and_no_pydantic_version():
    job = _jobs()["test-python-floors"]
    values = _runs(job) + [
        str(value) for step in job["steps"] for value in step.get("with", {}).values()
    ]
    for value in values:
        for banned in ("--python", "pydantic==", "pydantic-settings=="):
            assert banned not in value, value


def test_all_checks_fails_when_the_floors_job_fails():
    job = _jobs()["all-checks"]
    assert "test-python-floors" in job["needs"]
    assert any("needs.test-python-floors.result" in run for run in _runs(job))
