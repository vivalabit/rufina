import json

import httpx
import pytest

from app.services.parsers.careers.common import Source
from app.services.parsers.careers.recover_enterprise import collect
from app.services.parsers.scrapling_client import ScraplingClient


def run_board(platform, handler, **options):
    source = Source(
        platform,
        "Employer",
        "https://example.org/",
        "recover_enterprise",
        {"platform": platform, **options},
    )
    with ScraplingClient(transport=httpx.MockTransport(handler)) as client:
        return collect(source, client)


def test_servicenow_pagination_and_full_schema():
    def handler(request):
        if request.url.path == "/":
            n = request.url.params.get("page", "1")
            return httpx.Response(
                200,
                text=f'<p class="job-count">Displaying {n} to {n} of 2 matching jobs</p>'
                f'<a class="job" href="/jobs/{n}">Consultant</a>',
            )
        job = {
            "@type": "JobPosting",
            "title": "Consultant",
            "jobLocation": {"address": {"addressLocality": "Glattbrugg"}},
            "description": "Responsibilities " * 80,
        }
        return httpx.Response(
            200, text=f'<script type="application/ld+json">{json.dumps(job)}</script>'
        )

    rows = run_board("servicenow", handler, links="a.job")
    assert [row.url for row in rows] == ["https://example.org/jobs/1", "https://example.org/jobs/2"]
    assert rows[0].location == "Glattbrugg"


def test_alten_rejects_missing_jobs():
    def handler(request):
        return httpx.Response(
            200,
            text='<h3 class="wp-block-jobboard-filter__counts"><span>2</span></h3>'
            '<a href="/jobs/42">Analyst</a>',
        )

    with pytest.raises(ValueError, match="repeated"):
        run_board("alten", handler)


def test_infosys_links_to_requisition_instead_of_generic_apply_button():
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(
                200,
                text='<div class="ais-Stats-text">Showing 1 to 1 of 1 matching job</div>'
                '<a class="job" href="/global-careers/company-job/description/reqid/34BR">'
                '<div class="title">Consultant</div><div class="place">Baden</div></a>',
            )
        return httpx.Response(
            200,
            text='<a href="/apply">Apply now</a>'
            '<a href="/global-careers/company-job/apply/reqid/34BR">Apply now</a>'
            f'<div class="job-desc-wrapper">{"Full description " * 35}</div>',
        )

    (row,) = run_board("infosys", handler, links="a.job", card_title=".title", card_place=".place")
    assert row.title == "Consultant" and row.location == "Baden"
    assert row.apply_url == "https://example.org/global-careers/company-job/apply/reqid/34BR"


def test_sygnum_reads_the_actual_form_and_excludes_foreign_offices():
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(
                200,
                text='<section class="careers-block" data-loading="0" data-have-rows="1">'
                '<p class="careers-block__results-empty">No results</p>'
                '<li><a href="/1">Developer</a><span>Zurich, Switzerland</span></li>'
                '<li><a href="/2">Manager</a><span>Singapore</span></li></section>',
            )
        assert request.url.path == "/1"
        return httpx.Response(
            200, text=f'<form><div class="pbBody">{"Relevant skills " * 60}</div></form>'
        )

    (row,) = run_board("sygnum", handler, links="li a", up=1, card_title="a", card_place="span")
    assert row.title == "Developer"
    assert "Relevant skills" in row.description


def test_sygnum_hidden_empty_message_while_loading_is_not_a_success():
    page = '<div class="careers-block" data-loading="1"><p>No results</p></div>'
    with pytest.raises(ValueError, match="widget did not load"):
        run_board("sygnum", lambda req: httpx.Response(200, text=page))


def test_tcs_only_accepts_explicit_empty_state():
    empty = '<div data-testid="nojobs-message">The jobs you searched for are not available</div>'
    assert run_board("tcs", lambda req: httpx.Response(200, text=empty)) == []
    with pytest.raises(ValueError, match="count"):
        run_board("tcs", lambda req: httpx.Response(200, text="<main>Loading</main>"))


def test_tcs_reads_all_swiss_search_pages():
    def handler(request):
        if request.url.path.endswith("/search"):
            n = request.url.params["page"]
            return httpx.Response(
                200,
                text=f"<div>2 Results {n} – {n} of 2</div><ib-job-card>"
                f'<a data-testid="job-link" href="/candidate/next/en-CH/jobs/{n}J">Role</a>'
                "</ib-job-card>",
            )
        return httpx.Response(
            200,
            text='<div data-testid="card-header"><h1 data-testid="job-description-title">Analyst</h1>'
            '<div data-testid="location">Location : Zürich</div></div>'
            f'<div data-testid="card-description">{"Full job description " * 60}</div>',
        )

    jobs = run_board("tcs", handler)
    assert [j.location for j in jobs] == ["Zürich", "Zürich"]
