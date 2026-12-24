"""Work out, before anything is deployed, which image to deploy and which one to roll back to.

    python3 -m ci.release_plan IMAGE@DIGEST COMMIT_SHA PLAN_FILE

Everything a rollback needs is gathered here, so a registry outage in the middle of a deploy
cannot get in its way. Standard library only: CI runs this without installing anything.
"""

import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

COMMAND_TIMEOUT = 180
HEAD_LINE = re.compile(r"^(\S+) \(head\)$", re.MULTILINE)


@dataclass(frozen=True)
class Release:
    image: str
    commit: str
    migration_head: str


@dataclass(frozen=True)
class Plan:
    new: Release
    previous: Release | None
    # Why there is no previous release to roll back to. Empty when there is one.
    no_previous: str = ""

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Plan":
        data = json.loads(path.read_text(encoding="utf-8"))
        previous = data["previous"]
        return cls(
            new=Release(**data["new"]),
            previous=Release(**previous) if previous else None,
            no_previous=data["no_previous"],
        )


def run(*command: str) -> str:
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT,
        check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        raise RuntimeError(f"{command[0]} failed: {detail}")
    return result.stdout


def read_commit(image: str) -> str:
    """Return the GIT_SHA baked into the image, which is what its GET /version reports."""
    run("docker", "pull", "--quiet", image)
    variables = json.loads(run("docker", "image", "inspect", "-f", "{{json .Config.Env}}", image))
    values = dict(variable.split("=", 1) for variable in variables)
    return str(values.get("GIT_SHA", ""))


def read_migration_head(image: str) -> str:
    """Ask the image's own Alembic for its head.

    This runs the same migration files and Alembic version that `alembic upgrade head` uses at
    startup, so it cannot disagree with the image the way a label or a Git checkout could.
    """
    output = run("docker", "run", "--rm", "--network", "none", image, "alembic", "heads")
    heads = HEAD_LINE.findall(output)
    if len(heads) != 1:
        raise ValueError(f"expected exactly one Alembic head in {image}, got {output!r}")
    return str(heads[0])


def is_attested(image: str, commit: str) -> bool:
    return subprocess.run(["ci/verify-attestation.sh", image, commit], check=False).returncode == 0


def build_plan(image: str, commit: str) -> Plan:
    """The caller must already have verified the new image's attestation."""
    baked = read_commit(image)
    if baked != commit:
        raise ValueError(f"{image} was built from {baked or 'an unknown commit'}, not {commit}")
    new = Release(image, commit, read_migration_head(image))

    repository, digest = image.split("@")
    previous_digest = run("ci/production-tag.sh", "get", repository).strip()
    if not previous_digest:
        return Plan(new, None, "there is no `production` tag yet, so this is the first deploy")
    if previous_digest == digest:
        return Plan(new, None, "the `production` tag already points at this image")

    previous_image = f"{repository}@{previous_digest}"
    previous_commit = read_commit(previous_image)
    if previous_commit == commit:
        return Plan(new, None, "the `production` image was built from this same commit")
    # Checked before running any code from it: anyone who can write packages can move a tag.
    if not is_attested(previous_image, previous_commit):
        return Plan(new, None, f"the `production` image {previous_image} has no valid attestation")
    return Plan(new, Release(previous_image, previous_commit, read_migration_head(previous_image)))


def main(argv: list[str]) -> int:
    image, commit, plan_file = argv[1:]
    try:
        plan = build_plan(image, commit)
    except (RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        print(f"::error::Could not prepare the deploy, so nothing was deployed: {exc}")
        return 1
    plan.save(Path(plan_file))
    print(f"New:      {plan.new}")
    if plan.previous:
        print(f"Previous: {plan.previous}")
    else:
        print(f"::warning::No automatic rollback for this deploy: {plan.no_previous}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
