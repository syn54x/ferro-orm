"""Packaging Smoke runs its macos job on a release or by hand, never on a push to main.

GitHub at times has no macOS arm64 runner for a push and cancels the job after
900 s (#1003). The workflow files are read, not run.
"""

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
STEPS = [
    "Checkout repository",
    "Set up Python",
    "Build wheel",
    "Install wheel",
    "Import check",
    "Import check with the fastapi extra",
    "Import check with the litestar extra",
]


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _platforms(job: dict) -> list[dict]:
    return job["strategy"]["matrix"]["platform"]


def test_only_macos_jobs_are_skipped_on_push():
    jobs = _load("packaging-smoke.yml")["jobs"].values()
    for job in jobs:
        on_macos = [p for p in _platforms(job) if p["runner"].startswith("macos")]
        if on_macos:
            assert job.get("if") == "github.event_name != 'push'"
            assert len(_platforms(job)) == 1
            # A skipped job's name is not expanded, so a template would show raw.
            assert "${{" not in job["name"]
        else:
            assert "if" not in job


def test_every_platform_is_covered_with_the_same_steps():
    jobs = _load("packaging-smoke.yml")["jobs"].values()
    names = sorted(p["name"] for job in jobs for p in _platforms(job))
    assert names == ["linux", "macos", "windows"]
    for job in jobs:
        assert [step["name"] for step in job["steps"]] == STEPS
    # The macos job repeats the steps, so a drifted body must fail here.
    first, *rest = (job["steps"] for job in jobs)
    assert all(steps == first for steps in rest)


def test_a_release_calls_the_smoke_with_an_event_that_is_never_push():
    release = _load("release.yml")
    # PyYAML reads the key `on` as the boolean True.
    assert list(release[True]) == ["workflow_dispatch"]
    assert (
        release["jobs"]["packaging-smoke"]["uses"]
        == "./.github/workflows/packaging-smoke.yml"
    )


# A release asks GitHub for a macOS runner twice, not four times (#1208): the
# smoke check builds, installs and imports three of the four wheels before the
# release, and each native wheel is tested in the job that built it.
SMOKE_NAME = {
    "linux": "linux-x86_64",
    "macos": "macos-aarch64",
    "windows": "windows-x64",
}
TEST_STEPS = ["Install wheel", "Test import", "Run basic smoke test"]
NOT_ARM = "matrix.platform.name != 'linux-aarch64'"


def _build_wheels() -> dict:
    return _load("release.yml")["jobs"]["build-wheels"]


def _build_args(job: dict) -> str:
    step = next(s for s in job["steps"] if s["name"].startswith("Build wheel"))
    return step["with"]["args"]


def test_a_release_asks_for_two_macos_runners():
    # The release calls every job of packaging-smoke.yml, so every job counts.
    requests = []
    for name in ("release.yml", "packaging-smoke.yml"):
        for job in _load(name)["jobs"].values():
            for p in job.get("strategy", {}).get("matrix", {}).get("platform", []):
                if p["runner"].startswith("macos"):
                    requests.append(
                        job["name"].replace("${{ matrix.platform.name }}", p["name"])
                    )
    assert sorted(requests) == [
        "Build wheels (macos-aarch64)",
        "Packaging smoke check (macos)",
    ]


def test_every_wheel_is_built_before_the_release_by_one_job():
    preflight = _load("release.yml")["jobs"]["preflight-build-wheels"]
    assert [p["name"] for p in _platforms(preflight)] == ["linux-aarch64"]
    smoke = {}
    for job in _load("packaging-smoke.yml")["jobs"].values():
        for p in _platforms(job):
            smoke[SMOKE_NAME[p["name"]]] = (
                p["target"],
                p["manylinux"],
                _build_args(job),
            )
    built = {p["name"]: p for p in _platforms(_build_wheels())}
    assert sorted(built) == [
        "linux-aarch64",
        "linux-x86_64",
        "macos-aarch64",
        "windows-x64",
    ]
    for name, p in built.items():
        if name == "linux-aarch64":
            before = _platforms(preflight)[0]
            assert (before["target"], before["manylinux"]) == (
                p["target"],
                p["manylinux"],
            )
            assert _build_args(preflight) == _build_args(_build_wheels())
        else:
            assert smoke[name] == (
                p["target"],
                p["manylinux"],
                _build_args(_build_wheels()),
            )


def test_a_native_wheel_is_tested_where_it_was_built_before_upload():
    steps = _build_wheels()["steps"]
    names = [s["name"] for s in steps]
    assert names[names.index("Build wheels") :] == [
        "Build wheels",
        *TEST_STEPS,
        "Upload wheels",
    ]
    by_name = {s["name"]: s for s in steps}
    for name in TEST_STEPS:
        assert by_name[name]["if"] == NOT_ARM
    assert by_name["Install wheel"]["run"].splitlines() == [
        "python -m pip install --upgrade pip",
        "python -m pip install --find-links dist ferro-orm",
    ]
    assert "import ferro" in by_name["Test import"]["run"]
    assert "connect('sqlite::memory:')" in by_name["Run basic smoke test"]["run"]


def test_publish_waits_on_the_builds_and_no_test_wheels_job_remains():
    jobs = _load("release.yml")["jobs"]
    assert "test-wheels" not in jobs
    assert jobs["publish-pypi"]["needs"] == ["release", "build-wheels", "build-sdist"]
