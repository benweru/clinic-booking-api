"""Turn ci/grype-exceptions.toml into a Grype config, refusing expired or unexplained entries.

Grype's own ignore rules never expire, so a "temporary" exception would hide a vulnerability
for good. Standard library only: CI runs this before installing anything.
"""

import json
import sys
import tomllib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

MAX_LIFETIME = timedelta(days=90)
FIELDS = {"vulnerability", "package", "reason", "expires"}


def build_ignore_rules(config: dict[str, Any], today: date) -> list[dict[str, Any]]:
    """Return Grype ignore rules, or raise ValueError listing every invalid entry."""
    if unknown := set(config) - {"exception"}:
        raise ValueError(f"unknown top-level keys: {sorted(unknown)}")

    problems: list[str] = []
    rules: list[dict[str, Any]] = []
    for number, entry in enumerate(config.get("exception", []), start=1):
        label = f"exception #{number} ({entry.get('vulnerability', 'no vulnerability ID')})"
        if set(entry) != FIELDS:
            problems.append(f"{label}: needs exactly these fields: {sorted(FIELDS)}")
            continue
        texts = [entry[field] for field in ("vulnerability", "package", "reason")]
        if not all(isinstance(text, str) and text.strip() for text in texts):
            problems.append(f"{label}: vulnerability, package and reason must be non-empty text")
            continue
        expires = entry["expires"]
        if type(expires) is not date:
            problems.append(f"{label}: expires must be a TOML date such as 2027-01-31")
        elif expires < today:
            problems.append(f"{label}: expired on {expires}; fix it or justify it again")
        elif expires > today + MAX_LIFETIME:
            problems.append(f"{label}: expires more than {MAX_LIFETIME.days} days from now")
        else:
            rules.append(
                {
                    "vulnerability": entry["vulnerability"],
                    "package": {"name": entry["package"]},
                    "reason": f"{entry['reason']} (expires {expires})",
                }
            )
    if problems:
        raise ValueError("\n".join(problems))
    return rules


def main(argv: list[str]) -> int:
    config = tomllib.loads(Path(argv[1]).read_text(encoding="utf-8"))
    try:
        rules = build_ignore_rules(config, datetime.now(UTC).date())
    except ValueError as exc:
        print(f"Invalid vulnerability exceptions in {argv[1]}:\n{exc}", file=sys.stderr)
        return 1
    json.dump({"ignore": rules}, sys.stdout, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
