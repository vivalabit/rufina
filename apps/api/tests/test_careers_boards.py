import html
import json

import httpx
import pytest

from app.services.parsers.careers.boards import collect
from app.services.parsers.careers.common import Source


def read(handler, platform, **options):
    source = Source(
        "firm", "Firm", "https://company.ch/jobs/", "boards", {"platform": platform, **options}
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return collect(source, client)


def test_zoho_embedded_json_escapes_and_stable_public_links():
    board = "https://company.zohorecruit.eu/jobs/Careers"
    row = {
        "id": "123",
        "Posting_Title": "Cloud & Security",
        "City": "Zürich",
        "State": "Zürich",
        "Country": "Schweiz",
        "Job_Description": "Simple & safe",
        "Publish": True,
    }
    records = [
        row,
        {**row, "id": "124", "Publish": False},
        {**row, "id": "125", "City": "Berlin", "State": "Berlin", "Country": "Deutschland"},
    ]

    def handler(request):
        assert str(request.url) == board
        return httpx.Response(
            200, text=f'<input type="hidden" value="{html.escape(json.dumps(records))}" id="jobs">'
        )

    (job,) = read(handler, "zoho", board=board)
    assert job.title == "Cloud & Security"
    assert job.description == "Simple & safe"
    assert job.location == "Zürich, Schweiz"
    assert job.url == board + "/123"


def test_ostendis_uses_postal_address_when_listing_city_is_empty():
    token = "a" * 32
    link = "https://jobs.company.ch/publication/helpdesk/abc"

    def handler(request):
        if request.url.path == "/jobs/":
            return httpx.Response(
                200, text=f'<script id="ostendisLoader" data-token="{token}"></script>'
            )
        if request.url.host == "odm.ostendis.com":
            assert request.url.path.endswith(f"/jobs/{token}/DE")
            return httpx.Response(
                200,
                json={
                    "jobs": [{"id": 55, "title": "Helpdesk", "city": "", "detail": link}],
                    "error": {"message": ""},
                },
            )
        assert str(request.url) == link
        detail = {
            "@type": "JobPosting",
            "description": "Provide technical support",
            "jobLocation": {
                "address": {
                    "addressCountry": "CH",
                    "addressLocality": "Zürich",
                    "postalCode": "8048",
                }
            },
        }
        return httpx.Response(
            200,
            text=f'<script type="application/ld+json">{json.dumps(detail)}</script>'
            '<a href="/apply#bewerben">Apply</a>',
        )

    (job,) = read(handler, "ostendis", job_host="jobs.company.ch")
    assert job.description == "Provide technical support"
    assert job.location == "8048 Zürich, Switzerland"
    assert job.apply_url == "https://jobs.company.ch/apply#bewerben"


def test_pinus_load_more_extends_the_same_result_prefix():
    def handler(request):
        if request.method == "POST":
            params = json.loads(request.content)
            assert params["type"] == "job" and params["amount"] in {9, 18}
            jobs = [
                {
                    "id": i,
                    "title": "Beratung<br>für Weinfelden TG",
                    "type": "job",
                    "link": f"https://company.ch/jobs/{i}/",
                }
                for i in range(10)
            ]
            return httpx.Response(200, json={"items": jobs[: params["amount"]]})
        return httpx.Response(
            200,
            text='<main><div class="text-block"><p>Responsibilities</p></div>'
            '<div class="text-block">Experience</div></main><footer>Unrelated</footer>',
        )

    jobs = read(handler, "pinus")
    assert len(jobs) == 10 and len({job.external_id for job in jobs}) == 10
    assert jobs[0].title == "Beratung für Weinfelden TG"
    assert jobs[0].location == "Weinfelden TG"
    assert jobs[1].description == "Responsibilities\nExperience"


@pytest.mark.parametrize("platform", ["zoho", "ostendis"])
def test_missing_board_is_not_a_true_empty_result(platform):
    with pytest.raises(ValueError, match="Missing"):
        read(
            lambda _: httpx.Response(200, text="<html>Temporarily unavailable</html>"),
            platform,
            board="https://example.org/jobs",
            job_host="jobs.example.org",
        )
