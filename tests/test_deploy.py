"""The deploy scripts against a fake Render: its hook changes what the fake API serves."""

import json
import re
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from ci import render_hook
from ci.deploy import Deploy, Timing, main
from ci.release_plan import Plan, Release

ROOT = Path(__file__).parent.parent
KEY = "s3cretDeployKey"
SERVICE = "srv-privateserviceid"
REPOSITORY = "ghcr.io/benweru/clinic-booking-api"
OLD = Release(f"{REPOSITORY}@sha256:{'a' * 64}", "a" * 40, "0003")
NEW = Release(f"{REPOSITORY}@sha256:{'b' * 64}", "b" * 40, "0003")
NEW_WITH_MIGRATION = Release(NEW.image, NEW.commit, "0004")
FAST = Timing(before=1, go_live=1, smoke=0.3, interval=0.02)
DOCTORS = [
    {
        "id": "15a311fc-1e4a-5821-9ab1-8588e6f78a78",
        "name": "Dr. Amina Ochieng",
        "specialty": "Emergency Medicine",
        "created_at": "2026-12-23T22:00:00+03:00",
        "working_hours": [],
    }
]
OPENAPI = {
    "openapi": "3.1.0",
    "paths": dict.fromkeys(
        ["/version", "/doctors", "/doctors/{doctor_id}/availability", "/appointments"], {}
    ),
}


class FakeRender:
    def __init__(self, capture: pytest.CaptureFixture[str]) -> None:
        self.capture = capture
        self.printed = ""
        self.live = OLD.commit
        self.hook_statuses: list[int] = []  # answers before the default 200, in order
        self.hook_body = ""
        self.never_live: set[str] = set()
        self.goes_live_instead = ""
        self.broken: dict[str, dict[str, object]] = {}  # commit -> path -> body to serve
        self.cold_responses = 0  # 502s to serve before the API answers
        self.deployed: list[str] = []
        self.hook_paths: list[str] = []
        self.api_methods: set[str] = set()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.hook_url = f"{self.url}/deploy/{SERVICE}?key={KEY}"

    def output(self) -> str:
        self.printed += "".join(self.capture.readouterr())
        return self.printed

    def deploy(self, image: str) -> None:
        self.deployed.append(image)
        commit = {release.image: release.commit for release in (OLD, NEW)}[image]
        if commit in self.never_live:
            self.live = self.goes_live_instead or self.live
            return
        self.cold_responses = max(self.cold_responses, 2)
        self.live = commit

    def get(self, path: str) -> tuple[int, object]:
        if self.cold_responses:
            self.cold_responses -= 1
            return 502, "<html>Service waking up</html>"
        bodies: dict[str, object] = {
            "/version": {"commit": self.live},
            "/health/ready": {"status": "ready", "database": "ok"},
            "/doctors": DOCTORS,
            "/openapi.json": OPENAPI,
        }
        body = (bodies | self.broken.get(self.live, {}))[path]
        return (503, body) if path == "/health/ready" and body == "down" else (200, body)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status: int, body: object) -> None:
                data = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", f"{fake.url}/elsewhere?key={KEY}")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                fake.api_methods.add("GET")
                self._reply(*fake.get(self.path))

            def do_POST(self) -> None:
                parts = urlsplit(self.path)
                query = parse_qs(parts.query)
                if parts.path != f"/deploy/{SERVICE}" or query["key"] != [KEY]:
                    fake.api_methods.add("POST")
                    return self._reply(500, "unexpected write")
                fake.hook_paths.append(self.path)
                status = fake.hook_statuses.pop(0) if fake.hook_statuses else 200
                if status in (200, 202):
                    fake.deploy(query["imgURL"][0])
                return self._reply(status, fake.hook_body)

            def log_message(self, *_: object) -> None:
                pass

        return Handler


@pytest.fixture()
def render(capsys: pytest.CaptureFixture[str]) -> Iterator[FakeRender]:
    fake = FakeRender(capsys)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()
    # Every scenario also proves that it sends no writes and leaks no secret.
    assert fake.api_methods <= {"GET"}
    assert KEY not in fake.output()
    assert SERVICE not in fake.output()


def deploy(fake: FakeRender, new: Release = NEW, previous: Release | None = OLD) -> bool:
    reason = "" if previous else "there is no `production` tag yet"
    return Deploy(Plan(new, previous, reason), fake.hook_url, fake.url, FAST).run()


def test_success(render: FakeRender) -> None:
    assert deploy(render)
    assert render.deployed == [NEW.image]
    assert "DEPLOYED" in render.output()
    assert any("imgURL=" in path and "%2F" in path and "%40" in path for path in render.hook_paths)
    assert all(NEW.image not in path for path in render.hook_paths)


def test_queued_deploy_succeeds(render: FakeRender) -> None:
    render.hook_statuses = [202]
    assert deploy(render)
    assert "queued behind a deploy" in render.output()


def test_unclear_answer_is_retried(render: FakeRender) -> None:
    render.hook_statuses = [503, 429]
    assert deploy(render)
    assert render.deployed == [NEW.image]


@pytest.mark.parametrize("status", [302, 400, 401, 404, 409])
def test_refused_deploy_reports_the_old_version(render: FakeRender, status: int) -> None:
    render.hook_statuses = [status]
    render.hook_body = f"bad imgURL in {render.hook_url} for {SERVICE} with {KEY}"
    assert not deploy(render)
    output = render.output()
    assert render.deployed == []
    assert f"Render refused the deploy (HTTP {status}: bad imgURL" in output
    assert f"STILL SERVING: the previous version, {OLD.commit}" in output


def test_new_version_never_goes_live(render: FakeRender) -> None:
    render.never_live = {NEW.commit}
    assert not deploy(render)
    output = render.output()
    assert render.deployed == [NEW.image]
    assert "did not go live" in output
    assert f"STILL SERVING: the previous version, {OLD.commit}" in output
    assert "FIX FORWARD" not in output


def test_never_live_with_a_migration_warns_about_restarts(render: FakeRender) -> None:
    render.never_live = {NEW.commit}
    assert not deploy(render, new=NEW_WITH_MIGRATION)
    output = render.output()
    assert "STILL SERVING" in output
    assert "until it next restarts" in output
    assert "FIX FORWARD" in output


def test_wrong_commit_goes_live(render: FakeRender) -> None:
    render.never_live = {NEW.commit}
    render.goes_live_instead = "c" * 40
    assert not deploy(render)
    output = render.output()
    assert "Could not confirm that the previous version" in output
    assert "c" * 40 in output
    assert "STILL SERVING" not in output


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/health/ready", "down"),
        ("/doctors", []),
        ("/doctors", [{"id": "1", "name": "Dr. X"}]),
        ("/doctors", [DOCTORS[0] | {"id": "not-a-uuid"}]),
        ("/openapi.json", {"openapi": "3.1.0", "paths": {}}),
        ("/openapi.json", "<html>"),
    ],
)
def test_failed_smoke_test_rolls_back(render: FakeRender, path: str, body: object) -> None:
    render.broken = {NEW.commit: {path: body}}
    assert not deploy(render)
    assert render.deployed == [NEW.image, OLD.image]
    assert render.live == OLD.commit
    assert f"ROLLED BACK: {OLD.image}" in render.output()


def test_no_rollback_across_a_migration(render: FakeRender) -> None:
    render.broken = {NEW.commit: {"/doctors": []}}
    assert not deploy(render, new=NEW_WITH_MIGRATION)
    output = render.output()
    assert render.deployed == [NEW.image]
    assert "NOT ROLLED BACK: the database is now at 0004" in output
    assert "FIX FORWARD" in output


def test_no_rollback_without_a_previous_image(render: FakeRender) -> None:
    render.broken = {NEW.commit: {"/doctors": []}}
    assert not deploy(render, previous=None)
    output = render.output()
    assert render.deployed == [NEW.image]
    assert "NOT ROLLED BACK: there is no `production` tag yet" in output
    assert "FIX FORWARD" in output


@pytest.mark.parametrize("reason", ["refused", "never live"])
def test_failed_rollback_is_reported(render: FakeRender, reason: str) -> None:
    render.broken = {NEW.commit: {"/doctors": []}}
    if reason == "refused":
        render.hook_statuses = [200, 400]
    else:
        render.never_live = {OLD.commit}
    assert not deploy(render)
    assert render.live == NEW.commit
    output = render.output()
    assert "ROLLBACK FAILED" in output
    assert "ROLLED BACK" not in output


def test_rollback_that_is_also_unhealthy_points_elsewhere(render: FakeRender) -> None:
    render.broken = {commit: {"/health/ready": "down"} for commit in (OLD.commit, NEW.commit)}
    assert not deploy(render)
    assert "probably not this release" in render.output()


def test_unreachable_hook_leaks_nothing(render: FakeRender) -> None:
    url = f"http://127.0.0.1:1/deploy/{SERVICE}?key={KEY}"
    result = render_hook.trigger_deploy(url, NEW.image, 0)
    assert result == render_hook.HookResult(render_hook.Outcome.UNCLEAR, "no response (URLError)")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        f"http://api.render.com/deploy/{SERVICE}?key={KEY}",
        f"https://api.render.com/deploy/{SERVICE}",
        f"https://api.render.com/deploy/{SERVICE}?key={KEY}\nx",
        f"https://[broken/deploy/{SERVICE}?key={KEY}",
    ],
)
def test_bad_hook_url_stops_before_deploying(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], url: str
) -> None:
    monkeypatch.setenv("RENDER_DEPLOY_HOOK_URL", url)
    assert main(["deploy", "unused.json"]) == 1
    output = "".join(capfd.readouterr())
    assert "Nothing was deployed" in output
    assert KEY not in output
    assert SERVICE not in output


def test_command_reads_its_plan_and_environment(
    render: FakeRender, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    Plan(NEW, OLD).save(tmp_path / "plan.json")
    monkeypatch.setenv("RENDER_DEPLOY_HOOK_URL", f"{render.hook_url}\n")
    monkeypatch.setenv("PRODUCTION_URL", f"{render.url}/")
    monkeypatch.setattr("ci.deploy.Timing", lambda: FAST)
    assert main(["deploy", str(tmp_path / "plan.json")]) == 0
    assert render.live == NEW.commit


def test_slow_service_does_not_outlast_the_deadline(render: FakeRender) -> None:
    render.cold_responses = 10_000
    started = time.monotonic()
    assert not deploy(render)
    assert time.monotonic() - started < 5


def test_job_timeouts_cover_a_full_wait_and_rollback() -> None:
    workflow = ROOT / ".github/workflows/ci-cd.yml"
    if not workflow.exists():
        pytest.skip("the dev image does not contain the workflows")
    job = workflow.read_text().split("\n  deploy:\n")[1]
    total, *steps = (int(minutes) for minutes in re.findall(r"timeout-minutes: (\d+)", job))
    deploy_step = re.search(r"timeout-minutes: (\d+)(?:(?!- name).)*ci\.deploy", job, re.DOTALL)
    assert deploy_step is not None
    assert Timing().worst_case() < int(deploy_step[1]) * 60
    assert sum(steps) < total
