"""Duplicates: the same job twice in one discovery batch is stored once, and
postings of one job (several cities or sources) show once in the inbox."""

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import Header
from sqlalchemy import text
from sqlalchemy.engine import make_url

from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL or "test" not in (make_url(TEST_DATABASE_URL).database or ""),
    reason="set TEST_DATABASE_URL to a disposable *test* database",
)

USER = uuid.UUID("00000000-0000-0000-0000-00000000d201")
NOW = datetime.now(timezone.utc)


async def _reset(conn):
    await conn.execute(text(
        "TRUNCATE user_job_states, application_tracking, job_scores, candidate_skills, "
        "candidate_profiles, jobs, job_sources, users CASCADE"
    ))


async def test_same_job_twice_in_one_batch_is_stored_once():
    from app.core.database import engine
    from app.workers.discovery_tasks import _ingest_raw_jobs

    async with engine.begin() as conn:
        await _reset(conn)

    base = {"source_name": "remotive", "company": "Lemon.io", "title": "Senior Data Engineer",
            "location": "Remote", "raw_description": ""}
    await _ingest_raw_jobs([
        {**base, "job_url": "https://jobs.example.com/a"},
        {**base, "job_url": "https://jobs.example.com/b"},        # same fingerprint
        {**base, "title": "Data Engineer", "job_url": "https://jobs.example.com/a"},  # same URL
        {**base, "title": "Staff Data Engineer", "job_url": "https://jobs.example.com/c"},
    ])

    async with engine.connect() as conn:
        titles = sorted((await conn.execute(text("SELECT title FROM jobs"))).scalars())
    assert titles == ["Senior Data Engineer", "Staff Data Engineer"]


async def test_job_moved_to_a_new_link_does_not_block_the_batch():
    """A company moved a job to a new link and title but kept its id. The
    insert broke the one-job-per-id rule and took every new company-board
    job down with it, each day from 2026-11-28."""
    from app.core.database import engine
    from app.workers.discovery_tasks import _ingest_raw_jobs

    async with engine.begin() as conn:
        await _reset(conn)

    base = {"source_name": "curated", "source_type": "ats", "company": "Acme", "raw_description": ""}
    await _ingest_raw_jobs([
        {**base, "external_id": "id-1", "title": "Product Manager", "job_url": "https://jobs.example.com/acme/1"},
    ])
    await _ingest_raw_jobs([
        {**base, "external_id": "id-1", "title": "Principal Product Manager", "job_url": "https://acme.example.com/careers/1"},
        {**base, "external_id": "id-2", "title": "Data Engineer", "job_url": "https://acme.example.com/careers/2"},
        {**base, "external_id": "id-2", "title": "Data Engineer II", "job_url": "https://acme.example.com/careers/2b"},
    ])

    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT external_id, job_url FROM jobs ORDER BY external_id"))).all()
    assert [tuple(r) for r in rows] == [
        ("id-1", "https://acme.example.com/careers/1"),
        ("id-2", "https://acme.example.com/careers/2"),
    ]


async def _closed_job(title="Product Manager", days_old=60, status="expired", ext="old-1") -> uuid.UUID:
    """A company-board job from a while ago, its text already emptied."""
    from app.core.database import engine
    from app.workers.discovery_tasks import _ingest_raw_jobs

    link = f"https://jobs.example.com/acme/{ext}"
    await _ingest_raw_jobs([{
        "source_name": "curated", "source_type": "ats", "company": "Acme", "title": title, "location": "Remote",
        "external_id": ext, "job_url": link, "apply_url": link, "raw_description": "Old text",
    }])
    async with engine.begin() as conn:
        return (await conn.execute(text(
            "UPDATE jobs SET status = :s, discovered_at = :d, last_seen_at = :d, raw_description = NULL, "
            "raw_description_en = 'Old translation' WHERE external_id = :e RETURNING id"
        ), {"s": status, "d": NOW - timedelta(days=days_old), "e": ext})).scalar_one()


def _listing(ext, source="curated", title="Product Manager") -> dict:
    link = f"https://jobs.example.com/acme/{ext}"
    return {"source_name": source, "source_type": "ats", "company": "Acme", "title": title, "location": "Remote",
            "external_id": ext, "job_url": link, "apply_url": link, "raw_description": f"Text of {ext}"}


async def _jobs() -> dict:
    from app.core.database import engine

    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT id, status, job_url, apply_url, raw_description, raw_description_en, discovered_at, last_seen_at FROM jobs"
        ))).all()
    return {r.id: r for r in rows}


async def test_a_closed_job_its_company_lists_again_is_reopened(client):
    """The new listing matched the closed job by company, title and place, so
    it was skipped as known while the job stayed closed and hidden."""
    from app.core.database import engine
    from app.workers.discovery_tasks import _ingest_raw_jobs

    job_id = await _closed_job()
    # Listed twice (two teams): the first is taken, the second changes nothing.
    await _ingest_raw_jobs([_listing("new-1"), _listing("new-2")])

    jobs = await _jobs()
    assert list(jobs) == [job_id]
    job = jobs[job_id]
    assert job.status == "scored"
    assert job.job_url == job.apply_url == "https://jobs.example.com/acme/new-1"
    assert (job.raw_description, job.raw_description_en) == ("Text of new-1", None)
    assert job.discovered_at > NOW - timedelta(minutes=5) and job.last_seen_at > NOW - timedelta(minutes=5)
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM job_scores WHERE job_id = :j"), {"j": job_id})).scalar() == 1

    # The next search finds it open and leaves it as it is.
    await _ingest_raw_jobs([_listing("new-2")])
    assert (await _jobs())[job_id].job_url == "https://jobs.example.com/acme/new-1"


async def test_the_newest_closed_copy_is_the_one_reopened(client):
    from app.core.database import engine
    from app.workers.discovery_tasks import _ingest_raw_jobs

    older = await _closed_job(days_old=90, ext="old-1")
    newer = await _closed_job(title="Data Engineer", days_old=40, ext="old-2")
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE jobs SET canonical_hash = (SELECT canonical_hash FROM jobs WHERE id = :o)"), {"o": older})
    await _ingest_raw_jobs([_listing("new-1")])
    jobs = await _jobs()
    assert (jobs[newer].status, jobs[older].status) == ("scored", "expired")


async def test_other_job_sites_do_not_reopen_a_closed_job(client):
    """They go on listing jobs that have closed."""
    from app.workers.discovery_tasks import _ingest_raw_jobs

    job_id = await _closed_job()
    await _ingest_raw_jobs([_listing("x-1", source="arbeitnow")])
    jobs = await _jobs()
    assert list(jobs) == [job_id] and jobs[job_id].status == "expired"
    assert jobs[job_id].job_url == "https://jobs.example.com/acme/old-1"


async def test_a_closed_copy_stays_closed_while_another_is_open(client):
    from app.core.database import engine
    from app.workers.discovery_tasks import _ingest_raw_jobs

    closed = await _closed_job(ext="old-1")
    opened = await _closed_job(title="Data Engineer", ext="old-2", status="scored")
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE jobs SET canonical_hash = (SELECT canonical_hash FROM jobs WHERE id = :c)"), {"c": closed})
    await _ingest_raw_jobs([_listing("new-1")])
    jobs = await _jobs()
    assert (jobs[closed].status, jobs[opened].status) == ("expired", "scored")
    assert jobs[opened].job_url == "https://jobs.example.com/acme/old-2"


async def test_a_listing_we_know_by_its_id_does_not_reopen_another_job(client):
    """The listing is an open job that took a closed job's title."""
    from app.workers.discovery_tasks import _ingest_raw_jobs

    closed = await _closed_job(ext="old-1")
    renamed = await _closed_job(title="Data Engineer", ext="id-2", status="scored")
    await _ingest_raw_jobs([_listing("id-2") | {"job_url": "https://acme.example.com/careers/2"}])
    jobs = await _jobs()
    assert jobs[closed].status == "expired"
    assert jobs[renamed].job_url == "https://acme.example.com/careers/2"


@pytest.fixture
async def client():
    from app.main import app
    from app.api.deps import get_current_user_id
    from app.core.database import engine

    async with engine.begin() as conn:
        await _reset(conn)
        await conn.execute(text(
            "INSERT INTO users (id, email, name, role) VALUES (:u, 'dup@test.dev', 'D', 'user')"
        ), {"u": USER})
        await conn.execute(text(
            "INSERT INTO candidate_profiles (id, user_id, target_roles, remote_preference) "
            "VALUES (gen_random_uuid(), :u, ARRAY['Architect'], 'any')"
        ), {"u": USER})

    async def fake_user_id(x_test_user: str = Header()) -> uuid.UUID:
        return uuid.UUID(x_test_user)

    app.dependency_overrides[get_current_user_id] = fake_user_id
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers={"x-test-user": str(USER)},
    ) as c:
        yield c
    app.dependency_overrides.clear()


async def _job(company, title, location, score, days_old=1) -> uuid.UUID:
    from app.core.database import engine

    job_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO jobs (id, company, title, location, remote_type, status, discovered_at) "
            "VALUES (:id, :company, :title, :location, 'full_remote', 'scored', :d)"
        ), {"id": job_id, "company": company, "title": title, "location": location,
            "d": NOW - timedelta(days=days_old)})
        await conn.execute(text(
            "INSERT INTO job_scores (id, job_id, user_id, role_path, title_score, skill_score, "
            "seniority_score, industry_score, geo_score, remote_score, salary_score, visa_score, "
            "overall_fit, priority, score_version) "
            "VALUES (gen_random_uuid(), :j, :u, 'general', 0, 0, 0, 0, 0, 0, 0, 0, :fit, 'medium', 2)"
        ), {"j": job_id, "u": USER, "fit": score})
    return job_id


async def test_postings_of_one_job_show_once(client):
    madrid = await _job("Anthropic", "Applied AI Architect", "Madrid, Spain", 80)
    london = await _job("Anthropic", "Applied AI Architect", "London, UK", 85)
    await _job("anthropic ", "applied ai architect", "Seoul", 70)  # same job, different casing
    other = await _job("Anthropic", "Applied AI Architect, Industries", "London, UK", 75)
    single = await _job("Figma", "Solutions Architect", "Remote", 60)

    r = await client.get("/api/v1/jobs")
    body = r.json()
    assert [j["id"] for j in body["jobs"]] == [str(london), str(other), str(single)]
    assert body["total"] == 3
    assert [j["other_postings"] for j in body["jobs"]] == [2, 0, 0]

    # Pages and totals agree.
    r = await client.get("/api/v1/jobs", params={"page": 2, "page_size": 2})
    assert r.json()["total"] == 3 and [j["id"] for j in r.json()["jobs"]] == [str(single)]
    r = await client.get("/api/v1/jobs", params={"page": 3, "page_size": 2})
    assert r.json() == {"jobs": [], "total": 3, "page": 3, "page_size": 2}

    overview = (await client.get("/api/v1/analytics/overview")).json()
    assert overview["jobs_discovered"] == 3

    # Applying to one posting hides the job's other postings too.
    from app.core.database import engine
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO application_tracking (id, job_id, user_id, status) VALUES (gen_random_uuid(), :j, :u, 'applied')"
        ), {"j": madrid, "u": USER})
    r = await client.get("/api/v1/jobs")
    assert [j["id"] for j in r.json()["jobs"]] == [str(other), str(single)]
