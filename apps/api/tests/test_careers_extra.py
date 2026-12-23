import json

import httpx
import pytest

from app.services.parsers.careers.common import Source, clean_text
from app.services.parsers.careers.extra import collect


def _read(provider, handler, path="/jobs"):
    source = Source(
        "test", "Company", f"https://jobs.example{path}", "extra", {"provider": provider}
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return collect(source, client)


def test_hitachi_offsets_and_complete_descriptions():
    def handler(request):
        if request.url.path == "/jobs":
            offset = request.url.params["offset"]
            assert request.url.params["location"] == "Switzerland"
            item = {
                "url": f"https://jobs.example/detail/{offset}",
                "title": f"Engineer {offset}",
                "location": "Zurich",
                "applyNowUrl": f"https://apply.example/{offset}",
            }
            return httpx.Response(200, json={"items": [item], "totalNumber": 2})
        return httpx.Response(
            200, text='<div class="cmp-job-details__description-block"><p>Complete ad</p></div>'
        )

    jobs = _read("hitachi", handler, "/jobs?location=Switzerland")
    assert [j.external_id for j in jobs] == ["0", "1"]
    assert clean_text(jobs[1].description) == "Complete ad"
    assert jobs[1].apply_url == "https://apply.example/1"


def test_ipt_sitemap_and_regional_berne_spelling():
    def handler(request):
        if request.url.path == "/jobs":
            return httpx.Response(
                200,
                text="""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
                <url><loc>https://jobs.example/jobs/engineer</loc></url></urlset>""",
            )
        return httpx.Response(
            200,
            text="""
            <header><div><h1>Engineer</h1>Overview</div></header>
            <main><div class="ckedit"><p>Build applications</p>
            <li>Di Arbeitsort isch in Bärn</li></div></main>""",
        )

    (job,) = _read("ipt", handler)
    assert job.title == "Engineer"
    assert job.location == "Bern"
    assert "Build applications" in job.description


def test_pinpoint_keeps_qualification_sections_and_filters_by_location():
    posting = {
        "id": "12",
        "title": "Analyst",
        "location": {"city": "Zurich"},
        "url": "https://jobs.example/ad",
        "description": "Overview",
        "skills_knowledge_expertise_header": "Qualifications",
        "skills_knowledge_expertise": "Financial planning",
        "benefits": "Pension",
    }

    def handler(request):
        return httpx.Response(
            200, json={"data": [posting, {**posting, "location": {"city": "Miami"}}]}
        )

    (job,) = _read("pinpoint", handler)
    assert clean_text(job.description) == "Overview\nQualifications\nFinancial planning\nPension"


def test_phenom_uses_country_form_and_real_detail_page():
    def handler(request):
        if request.url.path == "/en/search-results":
            return httpx.Response(
                200,
                text='{"locale":"en_global","country":"global","pageId":"1","csrfToken":"token"}',
            )
        if request.url.path == "/widgets":
            assert request.headers["X-CSRF-TOKEN"] == "token"
            params = json.loads(request.content)
            assert params["selected_fields"] == {"country": ["Switzerland"]}
            item = {
                "title": "Consultant",
                "jobSeqNo": f"test{params['from']}",
                "multi_location": ["London", "Zurich"],
            }
            return httpx.Response(
                200,
                json={"refineSearch": {"status": 200, "totalHits": 2, "data": {"jobs": [item]}}},
            )
        return httpx.Response(
            200,
            text='<script type="application/ld+json">{"@type":"JobPosting","description":"Consulting"}</script>',
        )

    jobs = _read("phenom", handler, "/en/search-results")
    assert [j.external_id for j in jobs] == ["test0", "test1"]
    assert jobs[1].location == "London / Zurich"
    assert jobs[1].description == "Consulting"


def test_epam_accepts_country_only_and_extracts_swiss_benefits():
    def handler(request):
        params = request.url.params
        assert params["facets"] == "country=4000741400009107797"
        job = {
            "name": "Consultant",
            "unique_id": params["from"],
            "city": None,
            "description": "Consult",
            "category": {"responsibilities": ["Lead teams"]},
            "seo": {"url": "/en/vacancy/test-" + params["from"]},
            "benefits": [
                {"country": [{"name": "UK"}], "content": "UK policy"},
                {"country": [{"name": "Switzerland"}], "content": "Swiss policy"},
            ],
        }
        return httpx.Response(200, json={"data": {"total": 2, "jobs": [job]}})

    first, second = _read("epam", handler)
    assert first.location == "Switzerland"
    assert second.url == "https://jobs.example/en/vacancy/test-1"
    assert second.description == "Consult\nResponsibilities\nLead teams\nSwiss policy"


def test_mckinsey_career_gateway_uses_one_based_page_numbers():
    def handler(request):
        if request.url.host == "jobs.example":
            return httpx.Response(
                200,
                text='<script id="__NEXT_DATA__">{"runtimeConfig":{"GLOBAL_SEARCH_API_GATEWAY_ID":"test"}}</script>',
            )
        assert request.url.host == "gateway.mckinsey.com"
        assert request.url.params["countries"] == "Switzerland"
        number = request.url.params["start"]
        job = {
            "title": "Analyst",
            "jobID": number,
            "friendlyURL": "analyst-" + number,
            "cities": ["Milan", "Geneva"],
            "whatYouWillDo": "Advise",
            "yourBackground": "Economics",
        }
        return httpx.Response(200, json={"numFound": 2, "httpStatus": "OK", "docs": [job]})

    first, second = _read("mckinsey", handler)
    assert first.url == "https://jobs.example/jobs/jobs/analyst-1"
    assert second.location == "Geneva"
    assert second.description == "Advise\nEconomics"


def test_eightfold_fails_on_repeated_pages():
    def handler(request):
        return httpx.Response(200, json={"data": {"positions": [{"id": 1}], "count": 2}})

    with pytest.raises(ValueError, match="Incomplete"):
        _read("eightfold", handler, "/api/pcsx/search?domain=example")


def test_softgarden_handles_id_links_and_multiple_offices():
    def handler(request):
        job = {
            "title": "Designer",
            "@id": "https://jobs.example/1#jobposting",
            "jobLocation": [
                {"address": {"addressCountry": "DE"}},
                {"address": {"addressCountry": "CH"}},
            ],
            "employmentType": ["FULL_TIME"],
            "description": "Design",
            "responsibilities": "Review",
        }
        return httpx.Response(200, json={"numberOfItems": 1, "dataFeedElement": [{"item": job}]})

    (job,) = _read("softgarden", handler)
    assert job.url == "https://jobs.example/1"
    assert job.location == "DE / CH"
    assert job.description == "Design\nReview"
