"""A job site that fails must say so. Each runner used to log its error and
return as if all was well, so the search answered "ok" for 25 days while
no new company-board job was saved."""

import importlib

import pytest

from app.workers import discovery_tasks

SITES = [
    "remoteok", "arbeitnow", "jsearch", "himalayas", "remotive", "weworkremotely", "undutchables",
    "curated", "dailyremote", "workingnomads", "wellfound", "jobberman", "myjobmag",
]


class _NoRows:
    def all(self):
        return []


class _EmptyDatabase:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *args, **kwargs):
        return _NoRows()


@pytest.fixture
def broken_sites(monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("the site is down")

    async def names(*args, **kwargs):
        return ["Product Manager"]

    async def countries(*args, **kwargs):
        return {"NG"}

    for site in SITES:
        service = importlib.import_module(f"app.services.discovery.{site}_service")
        monkeypatch.setattr(service, "fetch_board_listings" if site == "curated" else "fetch_jobs", broken)
    for helper in ("_collect_all_keywords", "_collect_roles_one_per_user", "_collect_user_roles"):
        monkeypatch.setattr(discovery_tasks, helper, names)
    monkeypatch.setattr(discovery_tasks, "_collect_user_countries", countries)
    monkeypatch.setattr(discovery_tasks, "create_worker_session", lambda: _EmptyDatabase)


def test_every_runner_is_covered():
    runners = {n[len("_run_"):-len("_async")] for n in dir(discovery_tasks) if n.startswith("_run_") and n.endswith("_async")}
    assert runners == set(SITES)


@pytest.mark.parametrize("site", SITES)
async def test_a_failing_site_raises(site, broken_sites):
    with pytest.raises(RuntimeError, match="the site is down"):
        await getattr(discovery_tasks, f"_run_{site}_async")()


async def test_the_search_names_the_site_that_failed_and_finishes_the_rest(monkeypatch):
    from app.api.v1 import cron
    from app.services.maintenance import url_verifier

    async def works(*args, **kwargs):
        return {}

    async def broken():
        raise RuntimeError("duplicate id")

    monkeypatch.setenv("CRON_SECRET", "s")
    monkeypatch.setattr(discovery_tasks, "_run_curated_async", broken)
    monkeypatch.setattr(discovery_tasks, "_run_arbeitnow_async", works)
    monkeypatch.setattr(discovery_tasks, "_run_jsearch_async", works)
    monkeypatch.setattr(discovery_tasks, "quick_score_all_users", works)
    monkeypatch.setattr(discovery_tasks, "create_worker_session", lambda: _EmptyDatabase)
    monkeypatch.setattr(url_verifier, "verify_batch", works)

    answer = await cron.cron_discover_fast(authorization="Bearer s")
    assert answer["results"]["curated"].startswith("error") and "duplicate id" in answer["results"]["curated"]
    assert answer["results"]["arbeitnow"].startswith("ok") and answer["results"]["jsearch"].startswith("ok")
