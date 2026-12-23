"""
tests/test_publish_workflow.py  –  a 1.0 tag cannot be published by accident
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

yaml = pytest.importorskip("yaml")

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "publish.yml"


@pytest.fixture(scope="module")
def jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


@pytest.mark.parametrize(
    ("tag", "approved", "allowed"),
    [
        ("v0.1.0b12", "", True),
        ("v0.2.0", "", True),
        ("v1.0.0", "", False),
        ("v1.0.0rc1", "", False),
        ("v1.0.0", "1.0.0rc1", False),
        ("v1.0.0", "1.0.0", True),
        ("v10.0.0", "", False),
        ("version-one", "", False),
    ],
)
def test_only_an_approved_stable_version_passes(jobs, tag, approved, allowed):
    script = jobs["stable-gate"]["steps"][0]["run"]

    result = subprocess.run(
        ["bash", "-e", "-c", script],
        env={"PATH": os.environ["PATH"], "GITHUB_REF_NAME": tag, "APPROVED": approved},
        capture_output=True,
    )

    assert (result.returncode == 0) is allowed


@pytest.mark.parametrize("name", ["test", "build", "publish", "github-release"])
def test_every_release_job_waits_for_the_gate(jobs, name):
    chain = [name]
    while "needs" in jobs[chain[-1]]:
        chain.append(jobs[chain[-1]]["needs"])

    assert chain[-1] == "stable-gate"


def test_no_failure_can_be_ignored_on_the_way_to_pypi(jobs):
    """PyPI never takes a version back: a red or cancelled job must stop the release."""
    tests = yaml.safe_load((WORKFLOW.parent / "test.yml").read_text(encoding="utf-8"))["jobs"]
    assert jobs["test"]["uses"] == "./.github/workflows/test.yml"

    for name, job in {**tests, **jobs}.items():
        assert "continue-on-error" not in job, name
        for step in job.get("steps", []):
            assert "continue-on-error" not in step, (name, step.get("name"))
    for name, job in jobs.items():
        # always(), failure() and !cancelled() would run a job after a failed one.
        assert job.get("if", "startsWith(github.ref, 'refs/tags/')") == (
            "startsWith(github.ref, 'refs/tags/')"
        ), name


def test_only_this_workflow_can_upload():
    uploading = [
        path.name
        for path in WORKFLOW.parent.glob("*.yml")
        if "pypi-publish" in path.read_text(encoding="utf-8")
        or "twine upload" in path.read_text(encoding="utf-8")
    ]
    assert uploading == ["publish.yml"]


def test_the_next_django_runs_advisory_and_never_on_the_way_to_pypi():
    """A Django release that is not supported yet may fail without blocking
    anything; test.yml, which a release waits for, ignores no failure."""
    workflows = WORKFLOW.parent
    job = yaml.safe_load((workflows / "django-next.yml").read_text(encoding="utf-8"))["jobs"]["django-next"]

    assert job["continue-on-error"] is True
    assert any('"Django~=6.1.0"' in step.get("run", "") for step in job["steps"])
    for gating in (WORKFLOW, workflows / "test.yml"):
        parsed = yaml.safe_load(gating.read_text(encoding="utf-8"))  # comments dropped
        assert "django-next" not in str(parsed), gating.name
