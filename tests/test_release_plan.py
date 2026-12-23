"""Release planning and attestation checks, with fake `docker` and `gh` commands."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from ci.release_plan import Plan, Release, main

ROOT = Path(__file__).parent.parent
REPOSITORY = "ghcr.io/benweru/clinic-booking-api"
OLD_DIGEST, NEW_DIGEST = f"sha256:{'a' * 64}", f"sha256:{'b' * 64}"
OLD, NEW = f"{REPOSITORY}@{OLD_DIGEST}", f"{REPOSITORY}@{NEW_DIGEST}"
OLD_SHA, NEW_SHA = "a" * 40, "b" * 40

FAKE_COMMAND = """#!/usr/bin/env python3
import json, pathlib, sys
state = json.loads(pathlib.Path({state!r}).read_text())
args = sys.argv[1:]
with open({log!r}, "a") as log:
    log.write(json.dumps([pathlib.Path(sys.argv[0]).name, *args]) + "\\n")
if sys.argv[0].endswith("gh"):
    sys.exit(0 if args[2].removeprefix("oci://") in state["attested"] else 1)
if args[0] == "image":
    print(json.dumps(["PATH=/bin", "GIT_SHA=" + state["commits"].get(args[-1], "")]))
elif "crane" in " ".join(args):
    if state["production"].startswith("sha256:"):
        print(state["production"])
    else:
        sys.exit("Error: GET https://ghcr.io/v2/x/manifests/production: " + state["production"])
elif args[0] == "run":
    print(state["heads"][args[args.index("alembic") - 1]])
"""


class Fakes:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.log = folder / "calls.jsonl"
        self.state = {
            "attested": [OLD, NEW],
            "commits": {OLD: OLD_SHA, NEW: NEW_SHA},
            "heads": {OLD: "0003 (head)", NEW: "0003 (head)"},
            "production": OLD_DIGEST,
        }
        for name in ("docker", "gh"):
            command = folder / name
            command.write_text(
                FAKE_COMMAND.format(state=str(folder / "state.json"), log=str(self.log))
            )
            command.chmod(0o755)

    def calls(self, name: str) -> list[list[str]]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [call for line in lines if (call := json.loads(line))[0] == name]

    def save(self) -> None:
        (self.folder / "state.json").write_text(json.dumps(self.state))

    def plan(self) -> Plan | None:
        self.save()
        path = self.folder / "plan.json"
        return Plan.load(path) if main(["release_plan", NEW, NEW_SHA, str(path)]) == 0 else None


@pytest.fixture()
def fakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fakes:
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GITHUB_REPOSITORY", "benweru/clinic-booking-api")
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "docker-config"))
    monkeypatch.setenv("RETRY_DELAY", "0")
    return Fakes(tmp_path)


def test_plan_records_both_releases(fakes: Fakes) -> None:
    assert fakes.plan() == Plan(Release(NEW, NEW_SHA, "0003"), Release(OLD, OLD_SHA, "0003"))


def test_first_deploy_has_nothing_to_roll_back_to(fakes: Fakes) -> None:
    fakes.state["production"] = "MANIFEST_UNKNOWN: manifest unknown"
    plan = fakes.plan()
    assert plan is not None
    assert plan.previous is None
    assert "first deploy" in plan.no_previous


def test_registry_error_is_not_mistaken_for_a_first_deploy(fakes: Fakes) -> None:
    fakes.state["production"] = "DENIED: requested access to the resource is denied"
    assert fakes.plan() is None


def test_unattested_production_image_is_never_run_or_used(fakes: Fakes) -> None:
    fakes.state["attested"] = [NEW]
    plan = fakes.plan()
    assert plan is not None
    assert plan.previous is None
    assert "no valid attestation" in plan.no_previous
    assert not any(OLD in call and "alembic" in call for call in fakes.calls("docker"))


@pytest.mark.parametrize("same", ["digest", "commit"])
def test_same_release_is_not_a_rollback_target(fakes: Fakes, same: str) -> None:
    if same == "digest":
        fakes.state["production"] = NEW_DIGEST
    else:
        fakes.state["commits"] = {OLD: NEW_SHA, NEW: NEW_SHA}
    plan = fakes.plan()
    assert plan is not None
    assert plan.previous is None


@pytest.mark.parametrize("commit", ["", OLD_SHA], ids=["missing", "different"])
def test_image_from_another_commit_is_refused(fakes: Fakes, commit: str) -> None:
    fakes.state["commits"] = {OLD: OLD_SHA, NEW: commit}
    assert fakes.plan() is None


@pytest.mark.parametrize("heads", ["", "0003", "0004 (head)\n0005 (head)"])
def test_unclear_migration_head_stops_the_deploy(fakes: Fakes, heads: str) -> None:
    fakes.state["heads"] = {OLD: "0003 (head)", NEW: heads}
    assert fakes.plan() is None


def verify(image: str, commit: str = NEW_SHA) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["ci/verify-attestation.sh", image, commit], capture_output=True, text=True, check=False
    )


def test_attestation_check_pins_repository_workflow_ref_and_commit(fakes: Fakes) -> None:
    fakes.save()
    assert verify(NEW).returncode == 0
    (call,) = fakes.calls("gh")
    assert call == [
        *("gh", "attestation", "verify", f"oci://{NEW}"),
        *("--repo", "benweru/clinic-booking-api"),
        *("--signer-workflow", "benweru/clinic-booking-api/.github/workflows/image.yml"),
        *("--source-ref", "refs/heads/main"),
        *("--source-digest", NEW_SHA),
        "--deny-self-hosted-runners",
    ]


def test_failed_attestation_says_the_repository_must_be_public(fakes: Fakes) -> None:
    fakes.state["attested"] = []
    fakes.save()
    result = verify(NEW)
    assert result.returncode == 1
    assert "only created while the repository is PUBLIC" in result.stdout


@pytest.mark.parametrize("image", ["", REPOSITORY, f"{REPOSITORY}:latest", f"{NEW}; true"])
def test_image_must_be_an_exact_digest(fakes: Fakes, image: str) -> None:
    fakes.save()
    result = verify(image)
    assert result.returncode == 1
    assert "nothing to deploy" in result.stdout
    assert fakes.calls("gh") == []
