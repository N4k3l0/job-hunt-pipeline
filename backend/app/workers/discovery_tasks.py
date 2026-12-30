import asyncio
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.database import create_worker_session
from app.models.job import Job, JobEntity, JobSource
from app.models.user import User
from app.services.parsing.normalizer import (
    compute_canonical_hash,
    extract_city,
    normalize_country,
    classify_remote,
    get_or_create_source,
    normalize_url,
)

logger = logging.getLogger(__name__)

# The companies' own job boards. What they list is open for certain; other
# sites go on listing jobs that have closed.
COMPANY_BOARDS = "curated"


async def _ingest_raw_jobs(jobs: list[dict]) -> tuple[int, int]:
    """Process a batch of raw job dicts through the pipeline.

    Pipeline: bulk pre-filter → per-job dedup → normalize → store.
    Scoring is NOT done here — the cron handler calls _quick_score after
    all sources finish so this function stays cheap and bounded.
    """
    if not jobs:
        return 0, 0

    # Bulk pre-filter: load every existing canonical_hash + job_url in
    # one query, then short-circuit duplicates in memory before the
    # expensive per-row check_duplicate (4-5 DB queries each). With the
    # curated source landing 1000+ candidates per run, this turns a
    # 30-50s loop into ~2s.
    async with create_worker_session()() as db:
        seen_rows = await db.execute(
            select(Job.id, Job.canonical_hash, Job.job_url, Job.external_id, JobSource.name, Job.status,
                   Job.discovered_at)
            .outerjoin(JobSource, JobSource.id == Job.source_id)
        )
        ids_by_hash: dict[str, list] = {}
        ids_by_url: dict[str, list] = {}
        # The table allows one job per source and external id, so a job a
        # company moved to a new link and title is found by its id.
        id_by_external: dict[tuple[str, str], uuid.UUID] = {}
        found_at: dict[uuid.UUID, datetime] = {}
        closed: set[uuid.UUID] = set()
        for job_id, h, u, ext, source_name, status, discovered_at in seen_rows.all():
            found_at[job_id] = discovered_at
            if status == "expired":
                closed.add(job_id)
            if ext and source_name:
                id_by_external[(source_name, ext)] = job_id
            if status == "raw":
                continue
            if h:
                ids_by_hash.setdefault(h, []).append(job_id)
            if u:
                ids_by_url.setdefault(u, []).append(job_id)

    pre_filtered: list[dict] = []
    pre_skipped = 0
    still_listed: set = set()
    batch_hashes: set[str] = set()
    batch_urls: set[str] = set()
    batch_external: set[tuple[str, str]] = set()
    moved: dict = {}
    reopened: dict[uuid.UUID, dict] = {}
    for raw in jobs:
        # Compute the same fingerprint we'd compute downstream.
        company = raw.get("company", "Unknown")
        title = raw.get("title", "")
        location = raw.get("location")
        country = normalize_country(raw.get("country"))
        city = extract_city(location)
        canonical_hash = compute_canonical_hash(company, title, city, country)
        normalized_url = normalize_url(raw.get("job_url"))
        matches = ids_by_hash.get(canonical_hash, []) + (
            ids_by_url.get(normalized_url, []) if normalized_url else []
        )
        external_key = (raw.get("source_name", "unknown"), str(raw.get("external_id") or ""))
        known_id = id_by_external.get(external_key) if external_key[1] else None
        if (
            matches
            and external_key[0] == COMPANY_BOARDS
            and closed.issuperset(matches)
            and (known_id is None or known_id in matches)
        ):
            # The company lists a job we closed again, under a new link.
            # Only marking it as seen left it closed, so nobody saw it: 26
            # jobs on 2026-12-30. Open the newest copy as the new posting.
            job_id = known_id or max(matches, key=found_at.__getitem__)
            reopened[job_id] = raw | {"job_url": normalized_url}
            closed.discard(job_id)
            pre_skipped += 1
            continue
        if matches and (known_id is None or known_id in matches or not closed.issuperset(matches)):
            still_listed.update(matches)
            pre_skipped += 1
            continue
        if known_id is not None:
            # Same job, new link. Keep the new link, so the next board read
            # finds it by link, takes its new title and reopens it if closed.
            still_listed.add(known_id)
            if normalized_url:
                moved[known_id] = (normalized_url, raw.get("apply_url"))
            pre_skipped += 1
            continue
        # The same job twice in this batch (two sources, or a source that
        # repeats itself): keep the first. Checking only against the
        # database let 113 exact copies in.
        if (
            canonical_hash in batch_hashes
            or (normalized_url and normalized_url in batch_urls)
            or (external_key[1] and external_key in batch_external)
        ):
            pre_skipped += 1
            continue
        batch_hashes.add(canonical_hash)
        batch_external.add(external_key)
        if normalized_url:
            batch_urls.add(normalized_url)
        # Stash the precomputed values so we don't recompute them.
        raw["_canonical_hash"] = canonical_hash
        raw["_normalized_url"] = normalized_url
        pre_filtered.append(raw)

    logger.info(
        "Bulk pre-filter: %d candidates → %d to ingest (%d known dups skipped)",
        len(jobs), len(pre_filtered), pre_skipped,
    )

    # A source listing a job we already have means it's still open there.
    if still_listed:
        from sqlalchemy import update
        now = datetime.now(timezone.utc)
        ids = list(still_listed)
        async with create_worker_session()() as db:
            for start in range(0, len(ids), 1000):
                await db.execute(
                    update(Job).where(Job.id.in_(ids[start:start + 1000])).values(last_seen_at=now)
                )
            for job_id, (job_url, apply_url) in moved.items():
                values = {"job_url": job_url, **({"apply_url": apply_url} if apply_url else {})}
                await db.execute(update(Job).where(Job.id == job_id).values(**values))
            await db.commit()
        if moved:
            logger.info("%d known jobs moved to a new link", len(moved))

    if reopened:
        await _reopen_as_new(reopened)

    async with create_worker_session()() as db:
        stored = 0
        skipped = 0

        # Cache source records per (name, type) so we don't fire a DB
        # round trip for every candidate. With curated landing 1000+
        # rows that all share source_name="curated", this turns 1000
        # calls into 1.
        source_cache: dict[tuple[str, str], JobSource] = {}

        async def _resolve_source(name: str, stype: str) -> JobSource:
            key = (name, stype)
            cached = source_cache.get(key)
            if cached is not None:
                return cached
            src = await get_or_create_source(db, name, stype)
            source_cache[key] = src
            return src

        for raw in pre_filtered:
            try:
                company = raw.get("company", "Unknown")
                title = raw.get("title", "")
                location = raw.get("location")
                country = normalize_country(raw.get("country"))
                city = extract_city(location)
                external_id = raw.get("external_id")

                # Resolve source via the per-batch cache.
                source = await _resolve_source(
                    raw.get("source_name", "unknown"),
                    raw.get("source_type", "api"),
                )

                # Reuse the values we already computed in pre-filter rather
                # than recomputing the canonical hash and URL.
                normalized_url = raw.get("_normalized_url")
                canonical_hash = raw.get("_canonical_hash")

                # Bulk pre-filter already cleared canonical_hash + URL
                # collisions in O(1). Skipping the per-row `check_duplicate`
                # call (which fires 4-5 extra DB queries for source/external
                # ID matches and description similarity) keeps the cron
                # under budget — at the cost of slightly looser dedup on
                # the (source_id, external_id) and Jaccard-similarity axes.
                # In practice ATS sources have stable external_ids so this
                # is safe; if cross-source near-duplicates start sneaking
                # in we can re-enable for the affected sources.

                remote_type = (
                    raw.get("remote_type")
                    or classify_remote(location)
                    or classify_remote(title)
                    or classify_remote(raw.get("raw_description"), is_description=True)
                )

                # Pre-generate the Job UUID in Python so we can attach the
                # JobEntity in the same flush — no per-row `await
                # db.flush()` to round-trip to the DB and read back the
                # auto-generated id. With 1000 candidates that single
                # change saves 30+ seconds of latency. The Job model
                # already accepts an explicit `id`.
                job_id = uuid.uuid4()
                job = Job(
                    id=job_id,
                    external_id=external_id,
                    source_id=source.id,
                    company=company,
                    title=title,
                    location=location,
                    country=country,
                    remote_type=remote_type,
                    job_url=normalized_url,
                    apply_url=raw.get("apply_url"),
                    salary_text=raw.get("salary_text"),
                    salary_min=raw.get("salary_min"),
                    salary_max=raw.get("salary_max"),
                    salary_currency=raw.get("salary_currency"),
                    raw_description=raw.get("raw_description"),
                    raw_content=str(raw),
                    employment_type=raw.get("employment_type"),
                    seniority=raw.get("seniority"),
                    canonical_hash=canonical_hash,
                    status="enriched",
                    parsed_at=datetime.now(timezone.utc),
                    last_seen_at=datetime.now(timezone.utc),
                )
                db.add(job)

                # If we have description content, create basic entities.
                # Capture the visa-sponsorship flag too — Arbeitnow is the
                # only source that explicitly exposes it today, but if other
                # sources start returning it we want it without another
                # plumbing change.
                desc = raw.get("raw_description", "")
                visa_flag = raw.get("visa_sponsorship")
                eligible = raw.get("eligible_countries")
                if desc or visa_flag is not None or eligible:
                    entities = JobEntity(
                        job_id=job_id,
                        skills=raw.get("tags", []),
                        requirements=[],
                        keywords=[],
                        sponsorship_available=visa_flag if isinstance(visa_flag, bool) else None,
                        eligible_countries=eligible or None,
                    )
                    db.add(entities)

                stored += 1

            except Exception as e:
                logger.error("Failed to ingest job '%s': %s", raw.get("title"), e)
                continue

        await db.commit()
        logger.info("Ingestion complete: %d stored, %d duplicates skipped", stored, skipped)

    if reopened:
        # Their scores are from the old posting, maybe an older version.
        from app.workers.scoring_tasks import rescore_jobs_for_all_users
        await rescore_jobs_for_all_users(list(reopened))

    return stored, skipped


async def _reopen_as_new(listings: dict[uuid.UUID, dict]) -> None:
    """Open closed jobs again as the posting that lists them now: its link,
    its text (trim_jobs empties a closed job's) and today's date. The app's
    picks, the job reader and the daily email all go by the date a job was
    found. What users did with a job, dismissing it included, stays."""
    from sqlalchemy import update

    now = datetime.now(timezone.utc)
    async with create_worker_session()() as db:
        for job_id, raw in listings.items():
            values = {
                "status": "scored", "apply_url": raw.get("apply_url"),
                "discovered_at": now, "last_seen_at": now, "posted_at": None,
            }
            if raw.get("job_url"):
                values["job_url"] = raw["job_url"]
            if raw.get("raw_description"):
                # raw_description_en was a translation of the old text.
                values |= {"raw_description": raw["raw_description"], "raw_description_en": None}
            await db.execute(update(Job).where(Job.id == job_id, Job.status == "expired").values(**values))
        await db.commit()
    logger.info("%d closed jobs reopened: their company lists them again", len(listings))


async def quick_score_all_users(per_user_timeout: int = 20) -> dict[str, str]:
    """Run a single bounded scoring pass for every user, one after another.

    Called by cron handlers AFTER their sources finish, so ingest stays
    cheap and scoring is its own budget. Each user's pass is capped by
    the batch scorer (limit 300 newest unscored), and the wait_for here
    caps wall time per user, so a misbehaving user can't starve the
    others.

    One user takes about 4 seconds. All of them at once, with 10 seconds
    each, slowed each other down until every one ran out of time: most
    jobs added from 2026-11-30 to 2026-12-22 were never scored, so nobody
    saw them.
    """
    import time
    from app.workers.scoring_tasks import _batch_score_async

    async with create_worker_session()() as db:
        users_result = await db.execute(select(User.id))
        user_ids = [str(row[0]) for row in users_result.all()]

    results: dict[str, str] = {}
    for uid in user_ids:
        started = time.monotonic()
        try:
            await asyncio.wait_for(
                _batch_score_async(uid, rescore_all=False),
                timeout=per_user_timeout,
            )
            results[uid] = f"ok ({time.monotonic() - started:.1f}s)"
        except asyncio.TimeoutError:
            results[uid] = f"timeout after {time.monotonic() - started:.0f}s"
        except Exception as e:  # noqa: BLE001
            results[uid] = f"error: {type(e).__name__}: {e}"
    return results


# ── Keyword Collection ────────────────────────────────────────────────────────


# Core keywords that are ALWAYS in the discovery pool regardless of who is
# signed up. Without these, an early-user-base skewed toward AI ends up
# with zero PM strings in the keyword pool — which silently drops PM
# postings at the curated / RemoteOK / Arbeitnow filters and leaves new
# Note: there is no longer a hardcoded CORE_DISCOVERY_KEYWORDS set.
# The discovery pool is 100% user-driven. If no users want a role, we
# don't waste API calls searching for it. The pool grows automatically
# as new users join with new target_roles / skills.


async def _collect_all_keywords() -> list[str]:
    """Union of every user's target_roles + custom search_keywords +
    technical/tool skills. Deduplicated case-insensitively, sorted by
    frequency (the keyword the most users want appears first).

    Used by sources that take a keyword filter and can handle a moderate
    number of terms (RemoteOK / Arbeitnow / Himalayas / Remotive / WWR /
    DailyRemote — these fetch a feed and filter locally, so extra terms
    just relax the filter).

    Returns an EMPTY list if no users / no profiles have any of those
    fields populated. Callers should treat empty as "skip this source
    entirely" rather than substituting a hardcoded fallback — searching
    for nothing-in-particular pollutes the inbox for everyone.
    """
    from collections import Counter
    from app.models.candidate import CandidateProfile, CandidateSkill

    counter: Counter[str] = Counter()
    async with create_worker_session()() as db:
        # Roles + custom keywords from every profile.
        prof_result = await db.execute(
            select(CandidateProfile.search_keywords, CandidateProfile.target_roles)
        )
        for search_kw, target_roles in prof_result:
            for kw in (search_kw or []):
                cleaned = (kw or "").strip().lower()
                if len(cleaned) >= 2:
                    counter[cleaned] += 1
            for role in (target_roles or []):
                cleaned = (role or "").strip().lower()
                if len(cleaned) >= 2:
                    counter[cleaned] += 1

        # Technical + tool skills across every profile.
        skill_result = await db.execute(
            select(CandidateSkill.skill_name).where(
                CandidateSkill.category.in_(("technical", "tool"))
            )
        )
        for (skill_name,) in skill_result:
            cleaned = (skill_name or "").strip().lower()
            # Single letters / pure punctuation slip in if a user types
            # "C" or "+"; both would explode aggregator queries with noise.
            if len(cleaned) >= 2:
                counter[cleaned] += 1

    keywords = [kw for kw, _ in counter.most_common()]
    logger.info(
        "Discovery pool: %d unique keywords from user profiles (top 10: %s)",
        len(keywords), keywords[:10],
    )
    return keywords


async def _collect_user_countries() -> list[str]:
    """Union of every user's preferred_countries (2-letter ISO codes),
    deduplicated. Returns empty list when no users / no preferences.

    Used by sources that fan out per-country (Jobberman, MyJobMag) so we
    only spend API budget on countries someone actually targets. If a
    user adds NL to their preferences, the next cron picks it up; if
    the last user wanting CA leaves, CA stops being queried.
    """
    from app.models.candidate import CandidateProfile

    countries: set[str] = set()
    async with create_worker_session()() as db:
        result = await db.execute(select(CandidateProfile.preferred_countries))
        for (pref,) in result:
            for raw in (pref or []):
                code = (raw or "").strip().upper()
                if len(code) == 2 and code.isalpha():
                    countries.add(code)

    out = sorted(countries)
    logger.info(
        "User-driven country pool: %d countries %s",
        len(out), out or "(none — no users have preferred_countries set)",
    )
    return out


async def _collect_user_roles(limit: int = 8) -> list[str]:
    """Just target_roles + custom search_keywords (NO skills). Use for
    sources with a tight query budget where role-precision matters more
    than coverage breadth — JSearch's RapidAPI free tier is rate-limited,
    and Firecrawl-backed scrapers cost credits per query.

    Returns the top `limit` keywords ordered by how many users want
    each one — high-overlap roles first so the budget covers the most
    users with the fewest calls.

    Empty list when no users have roles set. Callers should skip rather
    than substitute a default.
    """
    from collections import Counter
    from app.models.candidate import CandidateProfile

    counter: Counter[str] = Counter()
    async with create_worker_session()() as db:
        result = await db.execute(
            select(CandidateProfile.search_keywords, CandidateProfile.target_roles)
        )
        for search_kw, target_roles in result:
            for kw in (search_kw or []):
                cleaned = (kw or "").strip().lower()
                if len(cleaned) >= 2:
                    counter[cleaned] += 1
            for role in (target_roles or []):
                cleaned = (role or "").strip().lower()
                if len(cleaned) >= 2:
                    counter[cleaned] += 1

    top = [kw for kw, _ in counter.most_common(limit)]
    logger.info(
        "Top-%d user-driven role keywords: %s",
        limit, top or "(none — no users have target_roles set)",
    )
    return top


def _one_role_per_user(role_lists: list[list[str]], limit: int, start: int = 0) -> list[str]:
    """Up to `limit` search terms taking users in turn: everyone's first
    role, then everyone's second, and so on, starting from user `start`.
    A role two users share is searched once. Each user's roles are in their
    own order, so the first is the one they care most about."""
    lists = [[r.strip().lower() for r in roles if r and len(r.strip()) >= 2] for roles in role_lists]
    lists = [roles for roles in lists if roles]
    if not lists:
        return []
    start %= len(lists)
    lists = lists[start:] + lists[:start]
    picked: list[str] = []
    for depth in range(max(len(roles) for roles in lists)):
        for roles in lists:
            if len(picked) >= limit:
                return picked
            if depth < len(roles) and roles[depth] not in picked:
                picked.append(roles[depth])
    return picked


async def _collect_roles_one_per_user(limit: int) -> list[str]:
    """Search terms for a source with only a few searches a day: one role
    per user in turn (see _one_role_per_user), not the roles most users
    share, which left users with rarer roles out entirely. When there are
    more users than searches, the starting user moves on each day."""
    from app.models.candidate import CandidateProfile

    async with create_worker_session()() as db:
        rows = (await db.execute(
            select(CandidateProfile.target_roles, CandidateProfile.search_keywords)
            .order_by(CandidateProfile.created_at)
        )).all()
    role_lists = [list(target_roles or []) + list(search_keywords or []) for target_roles, search_keywords in rows]
    start = datetime.now(timezone.utc).timetuple().tm_yday
    picked = _one_role_per_user(role_lists, limit, start)
    logger.info("One role per user, %d searches: %s", limit, picked or "(no users have roles set)")
    return picked


# ── RemoteOK ─────────────────────────────────────────────────────────────────


async def _run_remoteok_async():
    from app.services.discovery.remoteok_service import fetch_jobs

    keywords = await _collect_all_keywords()
    try:
        jobs = await fetch_jobs(keywords=set(keywords) if keywords else None)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("RemoteOK discovery failed: %s", e)
        raise


# ── Arbeitnow ────────────────────────────────────────────────────────────────


async def _run_arbeitnow_async():
    from app.services.discovery.arbeitnow_service import fetch_jobs

    keywords = await _collect_all_keywords()
    try:
        jobs = await fetch_jobs(
            visa_sponsorship=False,
            keywords=set(keywords) if keywords else None,
        )
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("Arbeitnow discovery failed: %s", e)
        raise


# ── JSearch ──────────────────────────────────────────────────────────────────


async def _run_jsearch_async():
    """JSearch is RapidAPI-rate-limited (free tier ~150 req/month).
    Five searches a day, one page each, stays inside it (5 × 30 = 150/month,
    at the wire). With that few, each user gets one of their roles searched
    rather than the five roles most users share. Skip if no users have
    roles set."""
    from app.services.discovery.jsearch_service import fetch_jobs

    queries = await _collect_roles_one_per_user(limit=5)
    if not queries:
        logger.info(
            "JSearch: skipping — no users have target_roles set yet"
        )
        return
    try:
        jobs = await fetch_jobs(queries=queries)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("JSearch discovery failed: %s", e)
        raise


# ── Himalayas (Nigeria-friendly remote board) ────────────────────────────────


async def _run_himalayas_async():
    from app.services.discovery.himalayas_service import fetch_jobs

    keywords = await _collect_all_keywords()
    try:
        jobs = await fetch_jobs(keywords=set(keywords) if keywords else None)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("Himalayas discovery failed: %s", e)
        raise


# ── Remotive (Nigeria-friendly remote board) ─────────────────────────────────


async def _run_remotive_async():
    from app.services.discovery.remotive_service import fetch_jobs

    keywords = await _collect_all_keywords()
    try:
        jobs = await fetch_jobs(keywords=set(keywords) if keywords else None)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("Remotive discovery failed: %s", e)
        raise


# ── WeWorkRemotely (RSS) ─────────────────────────────────────────────────────


async def _run_weworkremotely_async():
    from app.services.discovery.weworkremotely_service import fetch_jobs

    keywords = await _collect_all_keywords()
    try:
        jobs = await fetch_jobs(keywords=set(keywords) if keywords else None)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("WeWorkRemotely discovery failed: %s", e)
        raise


# ── Undutchables (NL specialist recruiter; Firecrawl scrape) ─────────────────


async def _run_undutchables_async():
    """Scrape Undutchables — a Netherlands-focused recruiter that places
    international (non-Dutch-speaking) candidates. Costs ~13 Firecrawl
    credits per run (1 listing + 12 detail pages capped).
    """
    from app.services.discovery.undutchables_service import fetch_jobs
    from app.services.parsing.normalizer import normalize_url

    keywords = await _collect_all_keywords()

    # Skip URLs already in our DB so we don't re-spend credits on the
    # same posting every run.
    skip_urls: set[str] = set()
    async with create_worker_session()() as db:
        result = await db.execute(
            select(Job.job_url).join(JobSource, Job.source_id == JobSource.id)
            .where(JobSource.name == "undutchables", Job.job_url.is_not(None))
        )
        for row in result.all():
            normalized = normalize_url(row[0])
            if normalized:
                skip_urls.add(normalized)

    try:
        jobs = await fetch_jobs(
            keywords=set(keywords) if keywords else None,
            skip_urls=skip_urls,
        )
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("Undutchables discovery failed: %s", e)
        raise


# ── Curated companies (Greenhouse / Lever / Ashby direct) ───────────────────


async def _run_curated_async():
    """Highest-signal source: poll a hand-picked list of remote-friendly
    companies on free public ATSes. Apply URLs are clean by construction
    (boards.greenhouse.io / jobs.lever.co / jobs.ashbyhq.com), so
    swipe-to-apply works end-to-end without redirect resolution.

    New jobs are kept when their title matches any user's target roles,
    search keywords or skills (whole words), so a PM user's "Product
    Manager" roles come in as well as an engineer's. Until 2026-10-11 no
    filter ran here, but the 30-per-company, 500-in-all cap meant only ~17
    companies ever added jobs; with every company taking turns, adding all
    of their 16k listings would fill the free database in weeks.
    """
    from app.services.discovery.curated_service import fetch_board_listings, pick_new_jobs, title_matcher
    from app.services.maintenance.board_listings import refresh_from_boards

    try:
        boards = await fetch_board_listings(keywords=None)
        # First, so jobs past each board's first 30 count as still open,
        # and renamed ones take their new title before new jobs are added.
        known: set[str] = set()
        logger.info("Curated boards: %s", await refresh_from_boards(boards.listed, known=known))
        # Only jobs the app doesn't have yet whose title matches some user's
        # roles or skills (most of the 16k listings are sales, finance and
        # the like, and the free database has room for ~500 MB), every
        # company taking turns.
        jobs = pick_new_jobs(boards.boards, known, titles=title_matcher(await _collect_all_keywords()))
        logger.info("Curated: %d new jobs to add from %d companies", len(jobs),
                    len({j.get("company") for j in jobs}))
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("Curated discovery failed: %s", e)
        raise


# ── DailyRemote (Cloudflare-gated remote board, ld+json scraping) ────────────


async def _run_dailyremote_async():
    from app.services.discovery.dailyremote_service import fetch_jobs

    keywords = await _collect_all_keywords()
    try:
        jobs = await fetch_jobs(keywords=set(keywords) if keywords else None)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("DailyRemote discovery failed: %s", e)
        raise


# ── Working Nomads (public JSON feed, no auth) ────────────────────────────────


async def _run_workingnomads_async():
    """Working Nomads exposes a free JSON feed at /api/exposed_jobs/.
    ~40-80 active rows per poll, ~65% Development category — strong
    supply for AI Eng / ML / Automation users."""
    from app.services.discovery.workingnomads_service import fetch_jobs

    keywords = await _collect_all_keywords()
    try:
        jobs = await fetch_jobs(keywords=set(keywords) if keywords else None)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("Working Nomads discovery failed: %s", e)
        raise


# ── Wellfound (formerly AngelList — startups via Firecrawl) ──────────────────


async def _run_wellfound_async():
    """Wellfound serves startup roles, often with direct apply. Plain
    HTTP gets 403'd (anti-bot); Firecrawl handles. Roles visited driven
    by users' target_roles (mapped to Wellfound-known slugs). Skips
    entirely when no user role maps to a known slug.
    ~18 credits/run when active."""
    from app.services.discovery.wellfound_service import fetch_jobs
    from app.services.parsing.normalizer import normalize_url

    user_roles = await _collect_user_roles(limit=20)
    if not user_roles:
        logger.info("Wellfound: skipping — no users have target_roles set")
        return

    skip_urls: set[str] = set()
    async with create_worker_session()() as db:
        result = await db.execute(
            select(Job.job_url).join(JobSource, Job.source_id == JobSource.id)
            .where(JobSource.name == "wellfound", Job.job_url.is_not(None))
        )
        for row in result.all():
            normalized = normalize_url(row[0])
            if normalized:
                skip_urls.add(normalized)
    try:
        jobs = await fetch_jobs(user_roles=user_roles, skip_urls=skip_urls)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("Wellfound discovery failed: %s", e)
        raise


# ── Jobberman (Nigeria's largest job board, plain HTML scrape) ──────────────


async def _run_jobberman_async():
    """Jobberman covers Nigeria-local jobs (mostly Lagos / Abuja). Plain
    httpx scrape — no Firecrawl, no API key. Only runs if at least one
    user has Nigeria (NG) in preferred_countries — wastes nothing if
    no user wants NG coverage."""
    from app.services.discovery.jobberman_service import fetch_jobs
    from app.services.parsing.normalizer import normalize_url

    countries = await _collect_user_countries()
    if "NG" not in countries:
        logger.info("Jobberman: skipping — no users have NG in preferred_countries")
        return

    skip_urls: set[str] = set()
    async with create_worker_session()() as db:
        result = await db.execute(
            select(Job.job_url).join(JobSource, Job.source_id == JobSource.id)
            .where(JobSource.name == "jobberman", Job.job_url.is_not(None))
        )
        for row in result.all():
            normalized = normalize_url(row[0])
            if normalized:
                skip_urls.add(normalized)
    try:
        jobs = await fetch_jobs(skip_urls=skip_urls)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("Jobberman discovery failed: %s", e)
        raise


# ── MyJobMag (Nigeria #2; JS-rendered, Firecrawl required) ──────────────────


async def _run_myjobmag_async():
    """MyJobMag is Nigeria's #2 board. Like Jobberman, only runs when a
    user wants NG. Firecrawl-based since the page is JS-rendered.
    ~10 credits/run."""
    from app.services.discovery.myjobmag_service import fetch_jobs
    from app.services.parsing.normalizer import normalize_url

    countries = await _collect_user_countries()
    if "NG" not in countries:
        logger.info("MyJobMag: skipping — no users have NG in preferred_countries")
        return

    skip_urls: set[str] = set()
    async with create_worker_session()() as db:
        result = await db.execute(
            select(Job.job_url).join(JobSource, Job.source_id == JobSource.id)
            .where(JobSource.name == "myjobmag", Job.job_url.is_not(None))
        )
        for row in result.all():
            normalized = normalize_url(row[0])
            if normalized:
                skip_urls.add(normalized)
    try:
        jobs = await fetch_jobs(skip_urls=skip_urls)
        if jobs:
            await _ingest_raw_jobs(jobs)
    except Exception as e:
        logger.error("MyJobMag discovery failed: %s", e)
        raise
