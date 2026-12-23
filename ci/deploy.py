"""Deploy the planned image to Render, prove it is live, and roll back only when that is safe.

    python3 -m ci.deploy PLAN_FILE

Environment: RENDER_DEPLOY_HOOK_URL (secret), PRODUCTION_URL.
Exits 0 only if the new image is live and passed its smoke tests. A successful rollback still
exits 1, because the release did not ship.
"""

import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from ci.live_api import smoke_test, wait_for_commit
from ci.release_plan import Plan, Release
from ci.render_hook import ATTEMPTS, TIMEOUT, HookResult, Outcome, is_valid, trigger_deploy

FIX_FORWARD = (
    "FIX FORWARD: merge a commit that fixes the problem and let it deploy. Do not use Render's "
    "Manual Deploy or Rollback: every start runs `alembic upgrade head`, and an image that does "
    "not know the database's current revision crashes there."
)


@dataclass(frozen=True)
class Timing:
    """Seconds. The deploy job's timeout-minutes must be longer than worst_case()."""

    before: float = 120  # find out what is live now, waking the service if it sleeps
    go_live: float = 20 * 60  # Render gives a new instance 15 minutes to become healthy
    smoke: float = 180
    interval: float = 10

    def worst_case(self) -> float:
        hook = ATTEMPTS * (TIMEOUT + self.interval)
        return self.before + 2 * (hook + self.go_live + self.smoke)


def error(message: str) -> None:
    print(f"::error::{message}", flush=True)


class Deploy:
    def __init__(self, plan: Plan, hook_url: str, base_url: str, timing: Timing) -> None:
        self.plan = plan
        self.hook_url = hook_url
        self.base_url = base_url
        self.timing = timing

    def request(self, release: Release) -> HookResult:
        print(f"Asking Render to deploy {release.image}", flush=True)
        result = trigger_deploy(self.hook_url, release.image, self.timing.interval)
        print(f"  {result.detail}", flush=True)
        return result

    def wait_for(self, commit: str | None, seconds: float) -> tuple[bool, str]:
        return wait_for_commit(self.base_url, commit, seconds, self.timing.interval)

    def smoke(self, commit: str) -> str | None:
        return smoke_test(self.base_url, commit, self.timing.smoke, self.timing.interval)

    def run(self) -> bool:
        new = self.plan.new
        print("What is live now?", flush=True)
        known, before = self.wait_for(None, self.timing.before)
        if not known:
            before = ""
        if before == new.commit:
            print(
                "::warning::This commit is already live, so /version cannot show whether Render "
                "switched to this particular build of it."
            )

        result = self.request(new)
        if result.outcome is Outcome.REJECTED:
            error(f"Render refused the deploy ({result.detail}). Nothing was deployed.")
            self.report_old_version(before)
            return False
        if result.outcome is Outcome.UNCLEAR:
            print("::warning::Render gave no clear answer. Checking whether it deploys anyway.")

        print(f"Waiting for {new.commit} to go live", flush=True)
        live, seen = self.wait_for(new.commit, self.timing.go_live)
        if not live:
            error(
                f"{new.commit} did not go live within {self.timing.go_live / 60:.0f} minutes. "
                f"Last answer: {seen}. Check the deploy in the Render dashboard. If it never "
                "goes live, also check that GIT_SHA is not set on the service."
            )
            if result.outcome is Outcome.QUEUED:
                print("Render had queued this deploy, so it may still go live later.")
            self.report_old_version(before)
            self.warn_about_migrations()
            return False

        print("Running read-only smoke tests", flush=True)
        problem = self.smoke(new.commit)
        if problem is None:
            print(f"DEPLOYED: {new.image} ({new.commit}) is live and passed its smoke tests.")
            return True
        error(f"{new.commit} is live but failed its smoke tests: {problem}")
        self.roll_back()
        return False

    def report_old_version(self, before: str) -> None:
        """Confirm that a release which never went live left the old one serving."""
        _, now = self.wait_for(before or None, self.timing.smoke)
        if before and now == before:
            print(f"STILL SERVING: the previous version, {before}, is live. No rollback needed.")
        elif now == self.plan.new.commit:
            error("The new version went live only now, and has NOT been smoke tested.")
        else:
            error(
                f"Could not confirm that the previous version ({before or 'unknown'}) is still "
                f"serving. Last answer: {now}"
            )

    def warn_about_migrations(self) -> None:
        """The new image may have migrated the database before it failed to become healthy."""
        previous = self.plan.previous
        if previous is None:
            print(
                "::warning::If this release adds a migration, it may already have run. The old "
                "version could then crash at its next restart. " + FIX_FORWARD
            )
        elif previous.migration_head != self.plan.new.migration_head:
            error(
                f"This release moves the database from {previous.migration_head} to "
                f"{self.plan.new.migration_head}, and that may already have happened. The old "
                "version keeps working until it next restarts, which on the free plan is after "
                "15 idle minutes. " + FIX_FORWARD
            )

    def roll_back(self) -> None:
        new, previous = self.plan.new, self.plan.previous
        if previous is None:
            error(f"NOT ROLLED BACK: {self.plan.no_previous}. " + FIX_FORWARD)
            return
        if previous.migration_head != new.migration_head:
            error(
                f"NOT ROLLED BACK: the database is now at {new.migration_head}, but the previous "
                f"image only knows {previous.migration_head}. " + FIX_FORWARD
            )
            return

        print(f"Rolling back: both images are at migration {new.migration_head}", flush=True)
        result = self.request(previous)
        if result.outcome is Outcome.REJECTED:
            error(f"ROLLBACK FAILED: Render refused it ({result.detail}). {new.commit} is live.")
            return
        live, seen = self.wait_for(previous.commit, self.timing.go_live)
        if not live:
            error(f"ROLLBACK FAILED: {previous.commit} did not go live. Last answer: {seen}")
            return
        problem = self.smoke(previous.commit)
        if problem:
            error(
                f"ROLLED BACK to {previous.commit}, but it fails the smoke tests too: {problem}. "
                "The cause is probably not this release. Check the database and Render."
            )
            return
        print(f"ROLLED BACK: {previous.image} ({previous.commit}) is live and healthy.")


def main(argv: list[str]) -> int:
    hook_url = os.environ.get("RENDER_DEPLOY_HOOK_URL", "").strip()
    if not is_valid(hook_url):
        error(
            "RENDER_DEPLOY_HOOK_URL is missing or is not a deploy hook URL. Set it as a secret in "
            "the `production` environment. Nothing was deployed."
        )
        return 1
    base_url = os.environ.get("PRODUCTION_URL", "").rstrip("/")
    if not base_url:
        error("PRODUCTION_URL is missing. Nothing was deployed.")
        return 1
    timing = Timing()
    # Local rehearsals only. CI never sets this, and a shorter wait cannot make a bad deploy pass.
    if override := os.environ.get("DEPLOY_GO_LIVE_SECONDS"):
        timing = replace(timing, before=60, go_live=float(override), smoke=60)
    return 0 if Deploy(Plan.load(Path(argv[1])), hook_url, base_url, timing).run() else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
