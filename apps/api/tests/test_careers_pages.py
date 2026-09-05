"""Contract tests for the Zurich employer registry and its inventory handoff."""

import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.database import Base
from app.core.identity import current_owner_id
from app.core.settings import Settings
from app.core.vacancy_sources import (
    DIRECT_COMPANY_PARSERS,
    SUPPORTED_VACANCY_SOURCE_IDS,
    DirectCompanyParserDefinition,
)
from app.models.applications import StoredApplicationRecord  # noqa: F401 (register test FK)
from app.models.job_search import JobSearchPresetCreateRequest
from app.models.jobs import DiscoveredVacancyRecord
from app.models.parsers import LinkedInSearchRequest
from app.services.discovered_vacancies import (
    discovered_vacancy_to_parsed_job,
    stable_job_id,
    upsert_discovered_vacancies,
)
from app.services.parser_validation import validate_parser_result
from app.services.parsers.careers import CareerSiteParser, normalize
from app.services.parsers.careers.common import Source, Vacancy, swiss_location
from app.services.parsers.companies import create_direct_company_parsers
from app.services.parsers.companies.base import DirectCompanyRequestError
from app.services.vacancy_search import canonical_job_url, deduplicate_jobs

BASE = "https://careers.example/jobs"
TEXT = "Build systems for our data platform, design backend APIs and review pull requests. " * 3


def search(responses, **options):
    def fetch(request):
        obj = responses[str(request.url)]
        return httpx.Response(200, text=obj) if isinstance(obj, str) else httpx.Response(obj)

    parser = CareerSiteParser(
        definition=DirectCompanyParserDefinition(
            id="sample",
            name="Company",
            careers_url=BASE,
            parser_path="",
            reader="pages",
            options=options,
        ),
        transport=httpx.MockTransport(fetch),
    )
    return parser.search(LinkedInSearchRequest(keywords="ignored", results_limit=1))


def test_registry_builds_every_parser_and_supports_select_all():
    parsers = create_direct_company_parsers(Settings(_env_file=None))
    assert len(parsers) == len(DIRECT_COMPANY_PARSERS)
    ids = list(SUPPORTED_VACANCY_SOURCE_IDS)
    assert len(ids) == len(set(ids))
    preset = JobSearchPresetCreateRequest(name="All", configId="sample", sources=ids)
    assert preset.sources == ids
    for definition in DIRECT_COMPANY_PARSERS:
        if not definition.reader:
            continue
        parser = parsers[definition.id]
        assert parser.parser_id == definition.id
        assert definition.full_catalog
        assert urlsplit(parser.base_url).scheme == "https"
        assert parser.source.options == definition.options
        assert len(definition.id) <= 32


def test_metadata_matches_web_and_docs():
    root = Path(__file__).resolve().parents[3]
    web = root / "apps/web"
    if not (web / "src").exists():
        pytest.skip("Web catalog is outside the standalone API image")
    catalog = (web / "src/lib/direct-company-catalog.ts").read_text()
    docs = (root / "docs/direct-companies.md").read_text()
    for site in DIRECT_COMPANY_PARSERS:
        if not site.reader:
            continue
        token = f'id: "{site.id}",'
        assert catalog.count(token) == 1
        block = catalog.split(token)[1].split("\n  },")[0]
        assert site.careers_url in block and site.name in block
        assert f"/company-logos/{site.id}.svg" in block
        assert (web / "public/company-logos" / (site.id + ".svg")).is_file()
        assert site.name in docs


def test_paginated_catalog_and_application_links():
    def listing(number):
        return (
            '<div id="search-results" data-total-pages="2" data-total-job-results="2">'
            f'<a href="/job/{number}">Engineer</a></div>'
            '<div class="pagination"><a href="/search/1">1</a></div>'
        )

    pages = {
        BASE: listing(1),
        "https://careers.example/search/2": listing(2),
        **{
            f"https://careers.example/job/{n}": (
                f"<main><h1>Engineer {n}</h1><p>{TEXT}</p>"
                f'<a href="/apply/{n}">Jetzt bewerben</a></main>'
            )
            for n in (1, 2)
        },
    }
    result = search(pages, match="/job/", pages="talentbrew")
    assert len(result.jobs) == 2
    assert result.jobs[1].apply_url == "https://careers.example/apply/2"
    assert TEXT.strip() in result.jobs[0].description
    pages["https://careers.example/search/2"] = listing(1)
    with pytest.raises(DirectCompanyRequestError, match="1 of 2"):
        search(pages, match="/job/", pages="talentbrew")


@pytest.mark.parametrize("status", [403, 404, 429, 503])
def test_incomplete_catalog_never_reports_empty_success(status):
    with pytest.raises(DirectCompanyRequestError):
        search(
            {BASE: '<a href="/job/1">A</a>', "https://careers.example/job/1": status}, match="/job/"
        )


def test_empty_board_can_publish_new_jobs_and_layout_changes_are_errors():
    opts = {"structured": True, "empty": "keine offenen Stellen"}
    assert not search({BASE: "<h2>Aktuell keine offenen Stellen</h2>"}, **opts).jobs
    with pytest.raises(DirectCompanyRequestError):
        search({BASE: "<p>Consent required</p>"}, **opts)
    data = {
        "@graph": [
            {
                "@type": "JobPosting",
                "title": "QA Engineer",
                "description": TEXT,
                "url": "/job/9",
                "jobLocation": {"address": {"addressLocality": "Winterthur"}},
            }
        ]
    }
    job = search(
        {BASE: f'<script type="application/ld+json">{json.dumps(data)}</script>'}, **opts
    ).jobs[0]
    assert job.location == "Winterthur"
    assert job.url == "https://careers.example/job/9"
    assert job.apply_url == job.url


def test_public_sitemap_is_scoped_to_employer():
    xml = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{}</loc></url></urlset>'
    opts = {"sitemap": True, "match": r"^/job/"}
    job = "https://careers.example/job/42"
    assert search({BASE: xml.format(job), job: f"<main><h1>SRE</h1>{TEXT}</main>"}, **opts).jobs
    with pytest.raises(DirectCompanyRequestError, match="host"):
        search({BASE: xml.format("https://unknown.example/job/42")}, **opts)


def test_same_title_at_two_locations_remains_distinct_in_inventory():
    cards = "".join(
        f"<article><h2>Engineer</h2><span>{city}</span><p>{TEXT}</p></article>"
        for city in ("Zürich", "Winterthur")
    )
    result = search({BASE: cards}, cards="article", title="h2", location_selector="span")
    jobs = deduplicate_jobs(result.jobs)
    assert len({stable_job_id(job) for job in jobs}) == 2
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    token = current_owner_id.set("career-test")
    try:
        with Session(engine) as session:
            for run_id in ("first", "second"):
                ingest = upsert_discovered_vacancies(session, jobs=jobs, run_id=run_id)
                session.commit()
            assert ingest.jobs_discovered_new == 0
            saved = session.scalars(select(DiscoveredVacancyRecord)).all()
            assert len(saved) == 2
            for record in saved:
                job = discovered_vacancy_to_parsed_job(record)
                assert job.apply_url.startswith(BASE)
                assert TEXT.strip() in job.description
    finally:
        current_owner_id.reset(token)
        engine.dispose()


@pytest.mark.parametrize("key", ["jobid", "jobId", "gh_jid", "yid", "jp"])
def test_query_identity_preserved_while_tracking_is_removed(key):
    def link(identifier, ref):
        return canonical_job_url(f"{BASE}?{key}={identifier}&ref={ref}")

    assert link(42, "x") == link(42, "y")
    assert link(42, "x") != link(43, "x")


def test_scoped_feeds_and_partial_delivery():
    source = Source("board", "Sample", BASE, "feeds", {})
    assert swiss_location("London / Dübendorf")
    assert swiss_location("Wallisellen")
    assert not swiss_location("US - Bellevue, Washington, United States")
    result = normalize(
        source,
        [
            Vacancy("Open Application", BASE + "/0", "Switzerland", TEXT),
            Vacancy("Support", BASE + "/1", "Berlin", TEXT),
            Vacancy("Cloud", BASE + "/2", "Opfikon", TEXT, "javascript:void(0)"),
            Vacancy("QA", BASE + "/3", "Zurich", "", detail_error="detail unavailable"),
        ],
    )
    validated, error = validate_parser_result(result)
    assert [job.title for job in validated.jobs] == ["Cloud", "QA"]
    assert validated.jobs[0].apply_url == BASE + "/2"
    assert error and "detail unavailable" in error


def test_watch_accepts_new_structured_openings_and_skips_contact_baseline():
    baseline = "<h2>Vacancies</h2><p>Send your CV</p>"
    opts = {
        "watch": True,
        "empty": "Vacancies Send your CV",
        "match": "/jobs/[^/]+",
        "location": "Zürich",
    }
    assert not search({BASE: baseline}, **opts).jobs
    with pytest.raises(DirectCompanyRequestError, match="confirmed empty"):
        search({BASE: "<p>Try again later</p>"}, **opts)
    data = {
        "@graph": [
            {"@type": "JobPosting", "title": "Developer", "url": "/jobs/dev", "description": TEXT}
        ]
    }
    jobs = search(
        {BASE: baseline + f'<script type="application/ld+json">{json.dumps(data)}</script>'}, **opts
    ).jobs
    assert [(job.title, job.location) for job in jobs] == [("Developer", "Zürich")]


def test_watch_does_not_turn_an_information_page_into_a_position():
    opts = {"watch": True, "empty": "No vacancies", "match": "/jobs/[^/]+", "location": "Zürich"}
    link = '<a href="/jobs/info">More</a>'
    target = BASE + "/info"
    with pytest.raises(DirectCompanyRequestError, match="Unconfirmed vacancy"):
        search({BASE: link, target: f"<main><h1>Code of conduct</h1>{TEXT}</main>"}, **opts)
    result = search(
        {BASE: link, target: f"<main><h1>Developer</h1>Requirements {TEXT}</main>"}, **opts
    )
    assert result.jobs[0].title == "Developer"


def test_not_an_ad_when_employer_invites_unsolicited_applications():
    source = Source("dswiss", "DSwiss", BASE, "feeds", {})
    assert not normalize(source, [Vacancy("Unsolicited Applications", BASE, "Zürich", TEXT)]).jobs
