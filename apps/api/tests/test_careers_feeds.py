import httpx
import pytest

from app.services.parsers.careers import normalize
from app.services.parsers.careers.common import Source
from app.services.parsers.careers.feeds import collect


def _read(provider: str, responses: dict, *, path="/board"):
    source = Source(
        "example",
        "Example AG",
        "https://example.ch/careers",
        "feeds",
        {"provider": provider, "feed_url": "https://board.example" + path},
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "board.example"
        data = responses[request.url.raw_path.decode()]
        if isinstance(data, httpx.Response):
            return data
        if isinstance(data, str):
            return httpx.Response(200, text=data)
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        return normalize(source, collect(source, client)).jobs


def test_ashby_keeps_secondary_offices_and_ignores_unlisted_roles():
    job = {
        "id": "id-1",
        "title": "Product Designer",
        "location": "London",
        "secondaryLocations": [
            {
                "location": "HQ",
                "address": {"postalAddress": {"addressLocality": "Zürich", "addressCountry": "CH"}},
            }
        ],
        "descriptionHtml": "<p>Research</p><p>Prototyping</p>",
        "jobUrl": "https://jobs.example/1",
        "applyUrl": "https://apply.example/1",
    }
    jobs = _read("ashby", {"/board": {"jobs": [{"isListed": False}, job]}})
    assert len(jobs) == 1
    assert jobs[0].location == "London / HQ (Zürich, CH)"
    assert jobs[0].description == "Research\nPrototyping"
    assert jobs[0].apply_url == job["applyUrl"]


def test_greenhouse_requests_escaped_content_and_checks_additional_offices():
    job = {
        "id": 101,
        "title": "Engineer",
        "company_name": "Third-party recruitment platform",
        "location": {"name": "London"},
        "offices": [{"name": "Zürich", "location": "CH"}],
        "absolute_url": "https://jobs.example/101",
        "content": "&lt;p&gt;Build &amp;amp; maintain.&lt;/p&gt;",
    }
    foreign = {
        **job,
        "absolute_url": "https://jobs.example/102",
        "location": {"name": "CH - Shanghai, China"},
        "offices": [],
    }
    ads = [job, foreign, {"title": "Internal Referral Program"}]
    jobs = _read("greenhouse", {"/board?content=true": {"jobs": ads, "meta": {"total": 3}}})
    assert len(jobs) == 1
    assert jobs[0].company == "Example AG"
    assert jobs[0].description == "Build & maintain."
    assert "Zürich" in jobs[0].location


def test_ashby_does_not_confuse_bellevue_in_the_us_with_the_swiss_town():
    us_office = {
        "location": "US-WA-Bellevue",
        "address": {"postalAddress": {"addressLocality": "Bellevue", "addressCountry": "US"}},
    }
    job = {
        **us_office,
        "id": "8",
        "jobUrl": "https://jobs.example/8",
        "title": "Developer",
        "descriptionPlain": "Work on the applications",
    }
    assert _read("ashby", {"/board": {"jobs": [job]}}) == []
    job["secondaryLocations"] = [{"location": "Zürich, Switzerland"}]
    assert len(_read("ashby", {"/board": {"jobs": [job]}})) == 1


def test_lever_includes_duties_and_benefits():
    job = {
        "text": "Recruiter",
        "id": "123",
        "hostedUrl": "https://jobs.example/123",
        "categories": {"location": "London", "allLocations": ["London", "Zürich"]},
        "description": "About us",
        "lists": [{"text": "Responsibilities", "content": "<li>Hiring</li>"}],
        "additional": "<p>Benefits</p>",
        "createdAt": 1704067200000,
    }
    (result,) = _read("lever", {"/board": [job]})
    assert result.location == "London / Zürich"
    assert result.description == "About us\nResponsibilities\nHiring\nBenefits"
    assert result.posted_at == "2024-01-01T00:00:00+00:00"


def test_workable_merges_repeated_shortcode_before_filtering():
    offer = {
        "title": "Developer",
        "shortcode": "abc",
        "url": "https://jobs.example/abc",
        "description": "<p>Full description with requirements</p>",
    }
    rows = [
        {**offer, "locations": [{"city": "London", "country": "UK"}]},
        {**offer, "locations": [{"city": "Zürich", "countryCode": "CH"}]},
        {**offer, "city": "Bern", "country": "Switzerland"},
    ]
    (result,) = _read("workable", {"/board?details=true": {"jobs": rows}})
    assert result.location == "London, UK / Zürich, CH / Bern, Switzerland"
    assert result.description == "Full description with requirements"


def test_recruitee_keeps_requirements_and_multiple_locations():
    offer = {
        "id": 77,
        "title": "Lead",
        "careers_url": "https://board.example/o/lead",
        "careers_apply_url": "https://board.example/o/lead/c/new",
        "description": "Lead a team.",
        "requirements": "Fluent German.",
        "locations": [{"city": "Berlin"}, {"city": "Bern", "country": "Switzerland"}],
    }
    (result,) = _read("recruitee", {"/board": {"offers": [{"status": "closed"}, offer]}})
    assert result.location == "Berlin / Bern, Switzerland"
    assert result.description == "Lead a team.\nFluent German."
    assert result.apply_url == offer["careers_apply_url"]


def test_teamtailor_follows_next_page_and_reads_schema_locations():
    offer = {
        "id": "public-id",
        "title": "Assistant",
        "url": "https://board.example/jobs/1",
        "content_html": "<p>Tasks</p>",
        "_jobposting": {
            "jobLocation": [{"address": {"addressLocality": "Küsnacht", "addressCountry": "CH"}}]
        },
    }
    pages = {"/board": {"items": [], "next_url": "?page=2"}, "/board?page=2": {"items": [offer]}}
    (result,) = _read("teamtailor", pages)
    assert result.location == "Küsnacht, CH"
    assert result.description == "Tasks"


def test_bamboohr_fetches_each_active_job_detail():
    active = {
        "jobOpeningName": "Sales",
        "jobOpeningShareUrl": "https://board.example/careers/1",
        "location": {"city": "Zürich", "addressCountry": "Switzerland"},
        "description": "Customer acquisition",
    }
    pages = {
        "/careers/list": {"result": [{"id": "1"}, {"id": "2"}]},
        "/careers/1/detail": {"result": {"jobOpening": active}},
        "/careers/2/detail": {"result": {"jobOpening": {"jobOpeningStatus": "Closed"}}},
    }
    (result,) = _read("bamboohr", pages, path="/careers/list")
    assert result.url == active["jobOpeningShareUrl"]
    assert result.description == "Customer acquisition"


def test_smartrecruiters_collects_every_page_and_every_section():
    pages = {}
    for offset in (0, 1):
        pages[f"/postings?limit=1&country=ch&offset={offset}"] = {
            "offset": offset,
            "totalFound": 2,
            "content": [{"id": str(42 + offset)}],
        }
        pages[f"/postings/{42 + offset}"] = {
            "name": f"Position {offset}",
            "location": {"city": "Lugano", "country": "ch"},
            "postingUrl": f"https://jobs.example/{offset}",
            "applyUrl": f"https://jobs.example/{offset}/apply",
            "jobAd": {
                "sections": {
                    "jobDescription": {"title": "Tasks", "text": "<p>Support</p>"},
                    "qualifications": {"title": "Skills", "text": "<p>Italian</p>"},
                }
            },
        }
    jobs = _read("smartrecruiters", pages, path="/postings?limit=1")
    assert [j.raw["id"] for j in jobs] == ["42", "43"]
    assert jobs[1].location == "Lugano, CH"
    assert jobs[1].description == "Tasks\nSupport\nSkills\nItalian"
    assert jobs[1].apply_url == "https://jobs.example/1/apply"


def test_personio_reads_combined_or_structured_descriptions_and_all_offices():
    xml = """<workzag-jobs>
        <position><id>12</id><name>Technician</name><office>Berlin</office>
          <additionalOffices><office>Zürich</office></additionalOffices>
          <jobDescriptionCombined><![CDATA[<p>Maintenance</p>]]></jobDescriptionCombined>
        </position>
        <position><id>23</id><name>Director</name><office>Switzerland</office>
          <jobDescriptions><jobDescription>
            <name>Duties</name><value>Manage teams</value>
          </jobDescription></jobDescriptions>
        </position>
    </workzag-jobs>"""
    jobs = _read("personio", {"/board": xml})
    assert jobs[0].location == "Berlin / Zürich"
    assert jobs[0].url == "https://board.example/job/12"
    assert jobs[0].description == "Maintenance"
    assert jobs[1].description == "Duties\nManage teams"


def test_personio_skips_non_swiss_and_open_applications_before_detail_requests():
    xml = """<workzag-jobs>
        <position><id>23</id><name>Director</name><office>Berlin</office></position>
        <position><id>42</id><name>Open application</name><office>Zürich</office></position>
    </workzag-jobs>"""
    assert _read("personio", {"/board": xml}) == []


@pytest.mark.parametrize(
    "provider,listing",
    [
        ("personio_html", '<a href="/job/12">Job</a>'),
        ("personio", "<workzag-jobs><position><id>12</id></position></workzag-jobs>"),
    ],
)
def test_personio_detail_when_xml_or_translation_unavailable(provider, listing):
    detail = """
      <h1 class="job-position-title">Engineer</h1>
      <div class="jb-attribute"><div>Prague, Zürich</div><div>Full time</div></div>
      <div class="detail-content-block">Job description</div>
      <div class="detail-content-block">About us</div>
      <a class="action-form-toggle" href="/job/12/apply">Apply</a>
    """
    (result,) = _read(provider, {"/board": listing, "/job/12": detail})
    assert result.description == "Job description\nAbout us"
    assert result.location == "Prague, Zürich"
    assert result.apply_url == "https://board.example/job/12/apply"


def test_empty_boards_are_distinguished_from_invalid_responses():
    assert _read("ashby", {"/board": {"jobs": []}}) == []
    assert _read("personio_html", {"/board": '<p class="no-jobs-title">No jobs</p>'}) == []
    with pytest.raises(ValueError):
        _read("ashby", {"/board": {"message": "try later"}})
    with pytest.raises(ValueError):
        _read("personio_html", {"/board": "<html>blocked</html>"})
    with pytest.raises(httpx.HTTPStatusError):
        _read("lever", {"/board": httpx.Response(503)})
    with pytest.raises(ValueError):
        _read("teamtailor", {"/board": {"items": [], "next_url": "/board"}})
    with pytest.raises(ValueError):
        _read(
            "smartrecruiters",
            {"/board?country=ch&offset=0": {"offset": 0, "totalFound": 2, "content": []}},
        )


@pytest.mark.parametrize("code", [200, 404, 429])
def test_smallpdf_only_uses_workable_when_ashby_is_removed(code):
    source = Source(
        "example",
        "Smallpdf",
        "https://board.example",
        "feeds",
        {"provider": "ashby", "workable_if_missing": "https://archive.example/widget"},
    )
    seen = []

    def respond(request):
        seen.append(request.url.host)
        if request.url.host == "board.example":
            return httpx.Response(code, json={"jobs": []})
        return httpx.Response(200, json={"jobs": []})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        if code == 429:
            with pytest.raises(httpx.HTTPStatusError):
                collect(source, client)
        else:
            assert collect(source, client) == []
    assert seen == (["board.example", "archive.example"] if code == 404 else ["board.example"])
