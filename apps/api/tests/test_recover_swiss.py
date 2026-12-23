import json

import httpx
import pytest

from app.services.parsers.careers import recover_swiss as reader
from app.services.parsers.careers.common import Source, Vacancy, clean_text
from app.services.parsers.scrapling_client import ScraplingClient


def _read(platform, handler):
    source = Source(
        "test", "Board", "https://example.ch/jobs", "recover_swiss", {"platform": platform}
    )
    with ScraplingClient(transport=httpx.MockTransport(handler)) as client:
        return reader.collect(source, client)


@pytest.mark.parametrize(
    ("platform", "empty"),
    [
        ("asparagus", "derzeit haben wir keine Vakanzen"),
        ("init7", "Zurzeit haben wir keine offenen Stellen"),
        ("upcircle", "No open positions at the moment"),
    ],
)
def test_empty_boards_require_positive_confirmation(platform, empty):
    def get(text):
        return _read(platform, lambda _: httpx.Response(200, text=f"<main>{text}</main>"))

    assert get(empty) == []
    with pytest.raises(ValueError, match="confirmed empty"):
        get("Open positions")


def test_planzer_recovers_workplace_and_apply_url():
    def handle(request):
        if request.url.path.endswith("api/json/"):
            return httpx.Response(
                200,
                json={
                    "additionalFields": {
                        "workplace": {"values": [{"id": "5612", "value": "Villmergen"}]}
                    },
                    "jobs": [
                        {
                            "workplace": "5612",
                            "sPublicationId": "54",
                            "jobtitle": "Chauffeur",
                            "deepLink": "https://live.solique.ch/Microsites/showPublication/abc",
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            text='<html><body><a href="https://live.solique.ch/planzer/apply/id/23/">Bewerben</a><p>'
            + "Aufgaben " * 25
            + "</p></body></html>",
        )

    [record] = _read("planzer", handle)
    assert record.location == "Villmergen"
    assert record.apply_url.endswith("/id/23/")
    assert "Aufgaben" in clean_text(record.description)


def test_jobylon_collects_all_divisions_and_deduplicates_language_widgets():
    calls = []

    def handle(request):
        if request.url.host == "example.ch":
            return httpx.Response(
                200,
                text='<iframe src="https://cdn.jobylon.com/jobs/company-groups/502/embed/v2/"></iframe>',
            )
        if request.url.host == "cdn.jobylon.com":
            return httpx.Response(
                200,
                text="""JBL.embed_v2['jobs'] = [
            {url: '/jobs/234-verkauf/', locations_text: 'Baselland, Schweiz'},
            {url: '/jobs/235-beratung/', locations_text: 'Zug'}];""",
            )
        calls.append(request.url.path)
        return httpx.Response(
            200,
            text='<script type="application/ld+json">'
            + json.dumps(
                {
                    "@type": "JobPosting",
                    "title": "Beratung",
                    "description": "Fachberatung in der Region",
                }
            )
            + "</script>",
        )

    rows = _read("jobylon", handle)
    assert sorted(calls) == ["/jobs/234-verkauf/", "/jobs/235-beratung/"]
    assert [r.location for r in rows] == ["Baselland, Schweiz", "Zug"]


def test_aeb_handles_both_languages_and_checks_location():
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/jobs":
            return httpx.Response(
                200, text='<div class="jobsList"><div class="noJobsAvailable"></div></div>'
            )
        if request.url.path.endswith("jobs.php"):
            return httpx.Response(
                200,
                text="""<div class="jobsList">
            <div class="job entry"><div class="location">Stuttgart</div></div>
            <div class="job entry" onclick="window.location.href = '/de/jobs/test'"><h4>Projektleitung</h4><div class="location">Zürich</div></div></div>""",
            )
        return httpx.Response(
            200, text='<div id="blockContentInner"><p>Aufgaben und Profil</p></div>'
        )

    [record] = _read("aeb", handle)
    assert record.location == "Zürich"
    assert calls == ["/jobs", "/de/arbeiten-bei-aeb/jobs.php", "/de/jobs/test"]


def test_zollikerberg_follows_embedded_pagination_and_omits_speculative_applications(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        page = len(calls)
        return httpx.Response(
            200,
            text=f"""<script>{{"currentPage":{page},"totalPages":2,"paginationSlug":"page"}}</script>
            <main><a href="https://stiftdia.pi-asp.de/bewerber-web#position,id={str(page) * 36}"><span>Spital</span><p>Pflege {page}</p></a>
            <a href="https://stiftdia.pi-asp.de/"><p>Jetzt spontan bewerben</p></a></main>""",
        )

    monkeypatch.setattr(reader, "_pi_details", lambda client, rows: rows)
    assert [j.title for j in _read("zollikerberg", handle)] == ["Pflege 1", "Pflege 2"]
    assert calls == ["/jobs", "/jobs/page/2"]


def test_pi_asp_rejects_lost_browser_callbacks():
    with (
        ScraplingClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="Loading"))
        ) as client,
        pytest.raises(ValueError, match="0 descriptions"),
    ):
        reader._pi_details(client, [Vacancy("Sales", "https://example.ch/position", "Zürich", "")])


def test_swisssign_does_not_import_other_post_brands():
    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, text='var CSRFToken = "test"')
        assert (
            "SwissSign" in json.loads(request.content)["facetFilters"]["cust_brandCompanyJobSearch"]
        )
        return httpx.Response(
            200,
            json={
                "totalJobs": 1,
                "jobSearchResult": [
                    {"response": {"id": 14, "cust_brandCompanyJobSearch": ["Other"]}}
                ],
            },
        )

    with pytest.raises(ValueError, match="employer filter"):
        _read("swisssign", handle)
