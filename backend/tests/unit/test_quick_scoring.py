"""After a job search, users are scored one after another. All at once,
they slowed each other down until every one ran out of time."""

import asyncio

from app.workers import discovery_tasks, scoring_tasks

USERS = ["a", "b", "c"]


class _Users:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *args, **kwargs):
        return self

    def all(self):
        return [(u,) for u in USERS]


async def test_users_are_scored_one_at_a_time(monkeypatch):
    at_once, most, done = 0, 0, []

    async def score(uid, rescore_all):
        nonlocal at_once, most
        at_once += 1
        most = max(most, at_once)
        await asyncio.sleep(0.01)
        at_once -= 1
        done.append(uid)

    monkeypatch.setattr(discovery_tasks, "create_worker_session", lambda: _Users)
    monkeypatch.setattr(scoring_tasks, "_batch_score_async", score)
    results = await discovery_tasks.quick_score_all_users()
    assert done == USERS and most == 1
    assert all(r.startswith("ok") for r in results.values())


async def test_one_users_trouble_does_not_stop_the_others(monkeypatch):
    async def score(uid, rescore_all):
        if uid == "a":
            await asyncio.sleep(5)
        if uid == "b":
            raise RuntimeError("bad profile")

    monkeypatch.setattr(discovery_tasks, "create_worker_session", lambda: _Users)
    monkeypatch.setattr(scoring_tasks, "_batch_score_async", score)
    results = await discovery_tasks.quick_score_all_users(per_user_timeout=0.05)
    assert results["a"].startswith("timeout") and results["b"].startswith("error") and results["c"].startswith("ok")
