from datetime import date, timedelta
from pathlib import Path

import pytest

from ci.grype_exceptions import MAX_LIFETIME, build_ignore_rules, main

TODAY = date(2027, 1, 15)
ENTRY = {
    "vulnerability": "CVE-2027-0001",
    "package": "libexample",
    "reason": "Not reachable from this API",
    "expires": TODAY + timedelta(days=30),
}


def test_valid_exception_becomes_a_grype_ignore_rule() -> None:
    assert build_ignore_rules({"exception": [ENTRY]}, TODAY) == [
        {
            "vulnerability": "CVE-2027-0001",
            "package": {"name": "libexample"},
            "reason": "Not reachable from this API (expires 2027-02-14)",
        }
    ]


@pytest.mark.parametrize("expires", [TODAY, TODAY + MAX_LIFETIME], ids=["today", "longest"])
def test_exception_is_valid_through_its_boundary_dates(expires: date) -> None:
    assert len(build_ignore_rules({"exception": [ENTRY | {"expires": expires}]}, TODAY)) == 1


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        (ENTRY | {"expires": TODAY - timedelta(days=1)}, "expired on 2027-01-14"),
        (ENTRY | {"expires": TODAY + MAX_LIFETIME + timedelta(days=1)}, "more than 90 days"),
        (ENTRY | {"expires": "2027-02-14"}, "must be a TOML date"),
        (ENTRY | {"reason": "  "}, "must be non-empty text"),
        ({k: v for k, v in ENTRY.items() if k != "reason"}, "needs exactly these fields"),
        ({k: v for k, v in ENTRY.items() if k != "expires"}, "needs exactly these fields"),
        (ENTRY | {"severity": "high"}, "needs exactly these fields"),
    ],
    ids=["expired", "too-long", "text-date", "blank-reason", "no-reason", "no-expiry", "extra"],
)
def test_invalid_exception_is_refused(entry: dict[str, object], problem: str) -> None:
    with pytest.raises(ValueError, match=problem):
        build_ignore_rules({"exception": [ENTRY, entry]}, TODAY)


def test_misspelled_table_name_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown top-level keys"):
        build_ignore_rules({"exceptions": [ENTRY]}, TODAY)


def test_expired_entry_fails_the_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "exceptions.toml"
    config.write_text(
        '[[exception]]\nvulnerability = "CVE-2020-0001"\npackage = "p"\n'
        'reason = "r"\nexpires = 2020-01-01\n'
    )
    assert main(["grype_exceptions.py", str(config)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "expired on 2020-01-01" in output.err
