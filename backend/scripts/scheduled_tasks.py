"""Scheduled work, run by the Railway "scheduler" cron service every 30 minutes.

Each run calls the backend's cron endpoints in order:
- 06:00–06:29 UTC: discover jobs from company boards and job APIs
- 06:30–06:59 UTC: discover jobs from remote-work job boards
- every run: score jobs that have no score yet, read new jobs with Claude,
  find full postings for jobs from LinkedIn alert emails, expire closed
  jobs, send the daily email (once a day per user, from DIGEST_HOUR_UTC on
  the backend), and (when REVIEWS_PER_USER_PER_DAY is above 0) review each
  user's best new matches

Environment:
    BACKEND_URL               e.g. https://backend-production-7e805.up.railway.app
    CRON_SECRET               the backend's cron secret
    ENRICH_JOBS_PER_RUN       jobs read per run (default 25)
    REVIEWS_PER_USER_PER_DAY  AI reviews per user per day (default 0: off)

`--discovery fast|remote|both` runs discovery now regardless of the time.
Exits non-zero if any step failed, so Railway marks the run as failed. A
job site or a user's scoring that failed inside a step counts too.
Standard library only: runs in any Python 3.10+ image.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DISCOVERY_TIMEOUT = 300
TASK_TIMEOUT = 180
# Up to 45s for each user.
SCORE_TIMEOUT = 300
# Preparing an application takes up to a minute; a run does up to three.
PREPARE_TIMEOUT = 240


# Railway's edge now and then answers "429 rate limited" at once, without
# passing the request on to the backend. Nothing ran, so asking again is
# safe: wait a little and try twice more before calling the step failed.
RATE_LIMITED_WAITS = (15, 45)


def _request(base_url: str, secret: str, path: str, timeout: int) -> tuple[bool, int | None, str]:
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {secret}", "User-Agent": "job-hunt-scheduler"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return True, response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return False, e.code, f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:500]}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return False, None, f"{type(e).__name__}: {e}"


def failed_parts(answer: object) -> list[str]:
    """The job sites and users a step couldn't finish. The backend carries
    on without them and answers 200, saying "ok (4.2s)", "timeout after
    150s" or "error ..." for each. Reading only the 200 hid that no new
    company-board job was saved from 2026-11-29 to 2026-12-23."""
    if not isinstance(answer, dict):
        return []
    failed = []
    for group in ("results", "scoring", "rescored"):
        outcomes = answer.get(group)
        if isinstance(outcomes, dict):
            failed += [
                f"{group} {name}: {outcome}" for name, outcome in outcomes.items()
                if isinstance(outcome, str) and not outcome.startswith("ok")
            ]
    return failed


def call(base_url: str, secret: str, path: str, timeout: int) -> bool:
    started = time.monotonic()
    ok, status, body = _request(base_url, secret, path, timeout)
    for wait in RATE_LIMITED_WAITS:
        if status != 429:
            break
        print(f"[rate limited] {path.split('?')[0]}: trying again in {wait}s", flush=True)
        time.sleep(wait)
        ok, status, body = _request(base_url, secret, path, timeout)
    elapsed = time.monotonic() - started
    failed: list[str] = []
    try:
        answer = json.loads(body)
        failed = failed_parts(answer)
        body = json.dumps(answer)[:2000]
    except ValueError:
        body = body[:2000]
    ok = ok and not failed
    print(f"[{'ok' if ok else 'FAILED'}] {path.split('?')[0]} in {elapsed:.1f}s: {body}", flush=True)
    for part in failed:
        print(f"  FAILED {part[:300]}", flush=True)
    return ok


def discovery_due(now: datetime) -> list[str]:
    if now.hour != 6:
        return []
    return ["fast"] if now.minute < 30 else ["remote"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--discovery", choices=["fast", "remote", "both"])
    args = parser.parse_args()

    base_url = os.environ.get("BACKEND_URL", "").strip()
    secret = os.environ.get("CRON_SECRET", "").strip()
    if not base_url or not secret:
        print("BACKEND_URL and CRON_SECRET must be set", file=sys.stderr)
        return 2
    if not base_url.startswith("http"):
        base_url = f"https://{base_url}"
    jobs_per_run = int(os.environ.get("ENRICH_JOBS_PER_RUN") or 25)
    reviews = int(os.environ.get("REVIEWS_PER_USER_PER_DAY") or 0)

    now = datetime.now(timezone.utc)
    if args.discovery == "both":
        discovery = ["fast", "remote"]
    elif args.discovery:
        discovery = [args.discovery]
    else:
        discovery = discovery_due(now)
    print(f"Scheduled run at {now.isoformat(timespec='seconds')}; discovery: {discovery or 'none'}", flush=True)

    results = []
    for kind in discovery:
        results.append(call(base_url, secret, f"/api/v1/cron/discover-{kind}", DISCOVERY_TIMEOUT))
    # Before reading: only jobs that score well for someone are read.
    results.append(call(base_url, secret, "/api/v1/cron/score-backlog", SCORE_TIMEOUT))
    results.append(call(base_url, secret, f"/api/v1/cron/enrich?limit={jobs_per_run}", TASK_TIMEOUT))
    results.append(call(base_url, secret, "/api/v1/cron/resolve-apply-links?limit=100", TASK_TIMEOUT))
    results.append(call(base_url, secret, "/api/v1/cron/job-alert-details?limit=10", TASK_TIMEOUT))
    results.append(call(base_url, secret, "/api/v1/cron/expire-stale?verify_limit=40", TASK_TIMEOUT))
    results.append(call(base_url, secret, "/api/v1/cron/send-digests", TASK_TIMEOUT))
    # Applications that waited for the AI, and users' best matches for those
    # who asked the app to prepare them.
    results.append(call(base_url, secret, "/api/v1/cron/prepare-applications?limit=3", PREPARE_TIMEOUT))
    # After a scoring change, users whose scores are from the old version
    # are rescored a couple at a time until none are left.
    results.append(call(base_url, secret, "/api/v1/cron/rescore-outdated?max_users=2", TASK_TIMEOUT))
    if reviews > 0:
        results.append(call(
            base_url, secret, f"/api/v1/cron/review-top-matches?per_user_daily={reviews}", TASK_TIMEOUT,
        ))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
