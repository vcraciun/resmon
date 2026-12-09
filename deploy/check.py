#!/usr/bin/env python3
"""Assert that a running resmon is the one we meant to deploy.

WHY THIS IS A FILE AND NOT A FEW LINES INSIDE THE YAML
    It started as `python3 -c "..."` inside a `run: |` block, and the workflow
    would not even parse: lines of a block scalar must be indented past the
    key, so Python indented at column 0 silently ends the block. GitHub then
    reports "This run likely failed because of a workflow file issue" with no
    line number.

    Embedded languages inside YAML inside a shell string have three levels of
    quoting and no syntax checking. As a file it is linted, runnable by hand,
    and - the part that matters for this course - called identically from
    GitHub Actions and from GitLab CI in section 4.

USAGE
    check.py http://host:8080 --version 1.2.3 --environment production
    check.py http://localhost:8000 --version sha-abc1234 --require-database
    check.py http://localhost:8000 --expect-readings 1
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def get(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def wait_for(url, seconds):
    """Poll until the service answers, instead of sleeping a fixed amount."""
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        try:
            return get(url)
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            last = exc
            time.sleep(2)
    raise SystemExit(f"FAIL: {url} did not answer within {seconds}s ({last})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("base", help="e.g. http://127.0.0.1:8080")
    ap.add_argument("--version", help="the tag the service must report")
    ap.add_argument("--environment", help="staging or production")
    ap.add_argument("--require-database", action="store_true",
                    help="fail unless the database is connected")
    ap.add_argument("--expect-readings", type=int, default=0,
                    help="record a sample, then require N rows in history")
    ap.add_argument("--wait", type=int, default=60, help="seconds to wait")
    a = ap.parse_args()

    base = a.base.rstrip("/")
    health = wait_for(f"{base}/healthz", a.wait)
    print(f"  healthz: {json.dumps(health, sort_keys=True)}")

    # The service answers before its database does - deliberately, since the
    # database is optional. So when a database is REQUIRED, keep asking until
    # it connects or the deadline passes, instead of judging the first answer.
    #
    # This was found the hard way: the first GitLab run started the app and
    # Postgres together, the app served /healthz immediately, and the check
    # failed on `database: error` while Postgres was still initialising. The
    # app was right, the check was impatient.
    if a.require_database and health.get("database") != "connected":
        deadline = time.monotonic() + a.wait
        while time.monotonic() < deadline:
            time.sleep(3)
            health = get(f"{base}/healthz")
            if health.get("database") == "connected":
                print(f"  database connected after waiting")
                break

    failures = []
    if health.get("status") != "ok":
        failures.append(f"status is {health.get('status')!r}, not 'ok'")

    # The crucial one. The OLD container is also healthy, so health alone never
    # proves a deployment happened; the reported version does.
    if a.version and health.get("version") != a.version:
        failures.append(
            f"version is {health.get('version')!r}, expected {a.version!r}"
            " - the old container may still be running, or the image tag was cached")

    if a.environment and health.get("environment") != a.environment:
        failures.append(
            f"environment is {health.get('environment')!r}, expected {a.environment!r}")

    if a.require_database and health.get("database") != "connected":
        failures.append(
            f"database is {health.get('database')!r} - the app cannot reach Postgres")

    if a.expect_readings:
        get(f"{base}/api/metrics")                   # write one
        rows = get(f"{base}/api/history").get("readings", [])
        if len(rows) < a.expect_readings:
            failures.append(
                f"history has {len(rows)} row(s), expected at least"
                f" {a.expect_readings} - the write path is broken")
        else:
            print(f"  history: {len(rows)} reading(s) stored and read back")

    if failures:
        for f in failures:
            print(f"FAIL: {f}", file=sys.stderr)
        return 1

    print(f"  OK: {base} is healthy"
          + (f", running {a.version}" if a.version else "")
          + (f" in {a.environment}" if a.environment else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
