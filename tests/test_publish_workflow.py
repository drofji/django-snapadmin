"""
tests/test_publish_workflow.py  –  a 1.0 tag cannot be published by accident
"""

import os
import subprocess
from pathlib import Path

import pytest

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
