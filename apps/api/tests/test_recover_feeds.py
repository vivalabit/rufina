import json
from types import SimpleNamespace

import httpx
import pytest

from app.services.parsers.careers import normalize, recover_feeds
from app.services.parsers.careers.common import Source, clean_text
from app.services.parsers.scrapling_client import ScraplingClient


def _read(platform, handler, *, board="https://careers.example/jobs"):
    source = Source(
        "test",
        "Company",
        "https://careers.example/jobs",
        "recover_feeds",
        {"platform": platform, "board": board},
    )
    with ScraplingClient(transport=httpx.MockTransport(handler)) as client:
        return normalize(source, recover_feeds.collect(source, client)).jobs


def _schema(**fields):
    job = {"@type": "JobPosting", **fields}
    return f'<script type="application/ld+json">{json.dumps(job)}</script>'


def test_hibob_uses_only_board_response_and_additional_swiss_offices(monkeypatch):
    job = {
        "id": "01",
        "title": "Architect",
        "description": "Build",
        "requirements": "<ul><li>Python</li></ul>",
        "postingLocations": [
            {"name": "Lisbon", "country": "Portugal"},
            {"name": "Zurich", "country": "Switzerland"},
        ],
    }

    def dynamic(client, url, *, page_setup, page_action):
        def on(event, receive):
            assert event == "response"
            receive(SimpleNamespace(url="https://wrong.example/api/job-ad", status=200))
            receive(
                SimpleNamespace(
                    url="https://careers.example/api/job-ad",
                    status=200,
                    json=lambda: {
                        "jobAdDetails": [
                            job,
                            {**job, "postingLocations": job["postingLocations"][:1]},
                            {**job, "title": "Unsolicited Applications"},
                        ]
                    },
                )
            )

        page = SimpleNamespace(on=on)
        page_setup(page)
        page_action(page)
        return httpx.Response(200, request=httpx.Request("GET", url))

    monkeypatch.setattr(ScraplingClient, "dynamic", dynamic)
    jobs = _read("hibob", lambda request: pytest.fail("Unexpected fetch"))
    assert len(jobs) == 1
    assert jobs[0].url == "https://careers.example/jobs/01"
    assert jobs[0].location == "Zurich, Switzerland"
    assert "Python" in jobs[0].description


def test_missing_dynamic_feed_is_not_reported_as_empty():
    with pytest.raises(ValueError, match="did not return jobAdDetails"):
        _read("hibob", lambda request: httpx.Response(200, text="<body>Loading</body>"))


def test_rheinmetall_handles_overlapping_pages_and_validates_total():
    pages = iter([["1"], ["1"], ["1"], ["2"]])

    def handler(request):
        if request.url.path == "/api/jobs":
            listing = {"uid": "abc"}
            if request.url.params:
                assert "Switzerland" in request.url.params["abcfilter"]
                listing.update(
                    hits=2,
                    pages=2,
                    mergedFilter={"countries": ["Switzerland"]},
                    results=[{"url": f"/de/job/{i}"} for i in next(pages)],
                )
            return httpx.Response(
                200, json={"elements": {"areablock": [{"data": {"search": listing}}]}}
            )
        job = _schema(
            title="Engineer",
            hiringOrganization={"name": "Subsidiary"},
            jobLocation={
                "address": {"addressLocality": ["Zürich"], "addressCountry": ["Switzerland"]}
            },
        )
        return httpx.Response(
            200,
            text=job
            + '<main><div class="wysiwyg">Tasks</div><div class="wysiwyg">Benefits</div></main>',
        )

    jobs = _read("rheinmetall", handler)
    assert [job.raw["id"] for job in jobs] == ["1", "2"]
    assert jobs[0].company == "Subsidiary"
    assert jobs[0].description == "Tasks\nBenefits"


def test_breezy_loads_only_swiss_listings_with_complete_schema():
    def handler(request):
        if request.url.path == "/jobs/json":
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "Engineer",
                        "url": "https://careers.example/jobs/p/engineer",
                        "id": "1",
                        "locations": [{"country": {"id": "CH"}, "city": "Zürich"}],
                    },
                    {"location": {"country": {"id": "US"}}},
                ],
            )
        assert request.url.path == "/jobs/p/engineer"
        return httpx.Response(200, text=_schema(description="<p>Complete</p>"))

    jobs = _read("breezy", handler)
    assert len(jobs) == 1
    assert jobs[0].description == "Complete"


def test_kyndryl_verifies_actual_office_and_deduplicates_feeds():
    calls = []

    def handler(request):
        if request.url.path.endswith("/feed/"):
            jobs = "".join(
                f"<item><title>Consultant</title><link>https://kyndryl.avature.net/careersmarketplace/JobDetail/{i}</link></item>"
                for i in ("1", "2")
            )
            return httpx.Response(200, text=f"<rss><channel>{jobs}</channel></rss>")
        calls.append(request.url.path)
        place = "Zurich, Switzerland" if request.url.path.endswith("1") else "Bogota, Colombia"
        return httpx.Response(
            200,
            text=f"""<article class="generalinformation">
            <div class="article__content__view__field__label">Location</div><div>{place}</div></article>
            <article class="description">Role</article><article class="description">Requirements</article>""",
        )

    jobs = _read("kyndryl", handler)
    assert len(calls) == 2 and len(jobs) == 1
    assert jobs[0].description == "Role\nRequirements"


def test_meta_uses_verified_regional_total_and_complete_description():
    def handler(request):
        if request.url.path == "/jobs":
            return httpx.Response(
                200, text='<p>1 Item</p><a href="/profile/job_details/4">Researcher</a>'
            )
        return httpx.Response(
            200,
            text=_schema(
                title="Researcher",
                jobLocation=[
                    {"name": "Zurich, Switzerland", "address": {"addressCountry": "CH"}},
                    {"name": "London, UK", "address": {"addressCountry": "GB"}},
                ],
                description="Lab",
                responsibilities="Research",
                qualifications="PhD",
            ),
        )

    jobs = _read("meta", handler)
    assert jobs[0].location == "Zurich, Switzerland"
    assert jobs[0].description == "Lab\nResponsibilities\nResearch\nQualifications\nPhD"
    with pytest.raises(ValueError, match="Incomplete Meta"):
        _read("meta", lambda request: httpx.Response(200, text="<body>12 Items</body>"))


def test_goldman_pages_roles_and_fetches_descriptions(monkeypatch):
    def widget(client, url, *args):
        page = httpx.URL(url).params["page"]
        row = {
            "externalSource": {"sourceId": page},
            "jobTitle": f"Analyst {page}",
            "locations": [{"country": "Switzerland", "city": "Zurich"}],
        }
        return {"data": {"roleSearch": {"totalCount": 2, "items": [row]}}}

    monkeypatch.setattr(recover_feeds, "_widget", widget)
    jobs = _read(
        "goldman",
        lambda request: httpx.Response(200, text='<div class="job-description">Complete</div>'),
    )
    assert [job.title for job in jobs] == ["Analyst 1", "Analyst 2"]
    assert jobs[1].description == "Complete"


def test_ublox_keeps_primary_and_secondary_swiss_roles(monkeypatch):
    rows = [
        {
            "id": str(i),
            "locations_legacy": [primary],
            "also_available_in": [secondary],
            "vacancy_name": "Engineer",
            "link_https": f"https://fs-4627.my.salesforce-sites.com/recruit/job?i={i}",
        }
        for i, (primary, secondary) in enumerate(
            (
                ("Thalwil, Switzerland", "Tampere, Finland"),
                ("Espoo, Finland", "Thalwil, Switzerland"),
            )
        )
    ]
    monkeypatch.setattr(
        recover_feeds,
        "_widget",
        lambda *args, **kwargs: {"results": [{"nbHits": len(rows), "hits": rows}]},
    )
    jobs = _read(
        "ublox", lambda request: httpx.Response(200, text='<div class="pbBody">Full ad</div>')
    )
    assert len(jobs) == 2
    assert all(job.description == "Full ad" for job in jobs)


def test_talentlink_distinguishes_details_and_application(monkeypatch):
    item = {
        "id": 7,
        "jobFields": {
            "jobTitle": "Software Engineer",
            "COUNTRYLABEL": "Switzerland",
            "SLOCATION": "Volketswil",
            "applicationUrl": "https://application.example/form",
            "jobNumber": "ABC",
        },
        "customFields": [{"title": "Benefits", "content": "Lunch"}],
    }
    monkeypatch.setattr(
        recover_feeds,
        "_widget",
        lambda *args: {"globals": {"jobsCount": 1}, "jobs": [item]},
    )
    jobs = _read("hapa", lambda request: pytest.fail("Unexpected request"))
    assert "details.html?jobId=7" in jobs[0].url
    assert jobs[0].apply_url == "https://application.example/form"
    assert clean_text(jobs[0].description) == "Benefits\nLunch"
