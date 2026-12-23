import json

import httpx
import pytest

from app.services.parsers.careers import swiss
from app.services.parsers.careers.common import Source, clean_text


def _collect(platform, handler, **opts):
    source = Source(
        "board", "Board", "https://jobs.example.ch/", "swiss", {"platform": platform, **opts}
    )
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        return swiss.collect(source, client)


def _schema(**extra):
    job = {
        "@type": "JobPosting",
        "title": "Koch &amp; Leiter",
        "description": "<p>Mittagessen zubereiten</p>",
        "jobLocation": {"address": {"addressCountry": "CH", "addressLocality": "Dübendorf"}},
        **extra,
    }
    return '<script type="application/ld+json">' + json.dumps({"@graph": [job]}) + "</script>"


def test_refline_requests_complete_catalog_and_deduplicates_translations():
    def handle(request):
        if request.url.path.endswith("search.html"):
            assert request.url.params["form.buttons.listAll"] == "1"
            return httpx.Response(
                200,
                text=(
                    '<a href="/123/456/pub/1/index.html">Koch</a>'
                    '<a href="/123/456/pub/2/index.html">Chef</a>'
                    '<a href="/987/543/pub/1/index.html">Partner</a>'
                ),
            )
        assert request.url.path == "/123/456/pub/1/index.html"
        return httpx.Response(
            200,
            text=_schema()
            + '<a href="https://apply.refline.ch/123/456/index.html?cid=3">Jetzt bewerben</a>',
        )

    (job,) = _collect("refline", handle, code="123")
    assert job.title == "Koch & Leiter"
    assert job.location == "Dübendorf"
    assert job.external_id == "456"
    assert job.apply_url.endswith("index.html?cid=3")
    assert clean_text(job.description) == "Mittagessen zubereiten"


def test_join_reads_all_pages_and_uses_stable_numeric_ids():
    def document(data):
        return httpx.Response(
            200,
            text='<script id="island-page-data">' + json.dumps({"pageData": data}) + "</script>",
        )

    def handle(request):
        if request.url.path == "/companies/demo":
            page = int(request.url.params["page"])
            country = "DE" if page == 1 else "CH"
            return document(
                {
                    "jobs": {
                        "pagination": {"page": page, "pageCount": 2},
                        "items": [{"title": "Pflege", "id": page, "country": {"iso3166": country}}],
                    }
                }
            )
        assert request.url.path == "/companies/demo/2"
        return document(
            {
                "job": {
                    "id": 2,
                    "status": "ONLINE",
                    "country": {"iso3166": "CH"},
                    "city": {"cityName": "Bern"},
                    "description": "Pflege und Betreuung",
                }
            }
        )

    (job,) = _collect("join", handle, code="demo")
    assert (job.location, job.description) == ("Bern", "Pflege und Betreuung")
    assert job.url == "https://join.com/companies/demo/2"


def _prospective_entry(key, country="Schweiz"):
    return {
        "viewkey": str(key),
        "title": "Verkauf",
        "links": {"directlink": f"https://jobs.example.ch/{key}"},
        "szas": {
            "sza_workplace.country": country,
            "sza_workplace.city": "Zürich",
            "sza_tasks": "Beratung",
            "sza_requirements": "Erfahrung",
            "sza_benefits_2": "Ferien",
        },
    }


def test_prospective_handles_capped_pages_and_filters_before_detail_calls():
    def handle(request):
        offset = int(request.url.params["offset"])
        record = _prospective_entry(offset, "Deutschland" if offset == 0 else "Schweiz")
        return httpx.Response(200, json={"offset": offset, "total": 2, "jobs": [record]})

    (job,) = _collect("prospective", handle, code="123")
    assert job.external_id == "1"
    assert job.description == "Beratung\nErfahrung\nFerien"
    assert job.location == "Zürich"


def test_prospective_rejects_truncated_pages():
    def handle(request):
        return httpx.Response(200, json={"offset": 0, "total": 2, "jobs": [_prospective_entry(1)]})

    with pytest.raises(ValueError, match="offset"):
        _collect("prospective", handle, code="123")


def test_prospective_fills_missing_sections_with_public_detail(monkeypatch):
    monkeypatch.setattr(swiss, "_next_request", 0)

    def handle(request):
        if request.url.host == "jobs.example.ch":
            return httpx.Response(
                200,
                text='<article id="tasks">Kasse</article><article id="skills">Freundlich</article>',
            )
        record = _prospective_entry(1)
        del record["szas"]["sza_tasks"]
        del record["szas"]["sza_requirements"]
        return httpx.Response(200, json={"offset": 0, "total": 1, "jobs": [record]})

    (job,) = _collect("prospective", handle, code="123")
    assert clean_text(job.description).splitlines() == ["Kasse", "Freundlich", "Ferien"]


def test_solique_uses_complete_api_and_removes_mobile_copy():
    def handle(request):
        if request.url.path == "/api/json/":
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "sPublicationId": "33",
                            "jobtitle": "Klassenassistenz",
                            "location": "Uster",
                        }
                    ]
                },
            )
        assert request.url.path == "/job/details/33/"
        return httpx.Response(
            200, text='<body><p>Aufgaben</p><div id="wrapper-mobile">Aufgaben</div></body>'
        )

    (job,) = _collect("solique", handle)
    assert clean_text(job.description) == "Aufgaben"
    assert job.location == "Uster"


def test_abacus_keeps_public_job_and_apply_links_distinct():
    def handle(request):
        if request.url.path.endswith("/portal/variables"):
            return httpx.Response(200, json={"jobPortalId": "abc"})
        assert request.url.params["job-portal-id"] == "abc"
        return httpx.Response(
            200,
            json=[
                {
                    "JobTitle": "Praktikum",
                    "PlaceOfWorkCountry": "CH",
                    "PlaceOfWorkCity": "Kloten",
                    "Tasks": "&lt;p&gt;Testen&lt;/p&gt;",
                    "Requirements": "Ausbildung",
                    "PublicationUrlAbacusJobPortal": "https://jobs.example.ch/12",
                    "ApplicationUrl": "https://jobs.example.ch/12/apply",
                    "PublicationId": "12",
                }
            ],
        )

    (job,) = _collect("abacus", handle, code="demo")
    assert job.apply_url == job.url + "/apply"
    assert clean_text(job.description).splitlines() == ["Testen", "Ausbildung"]


def test_umantis_follows_navigation_in_results():
    def handle(request):
        if request.url.path == "/Jobs/All":
            if "p" in request.url.params:
                return httpx.Response(200, text='<a href="/Vacancies/2/Description/1">B</a>')
            nav = json.dumps(
                {
                    "TableCurrentPage": 1,
                    "TableTotalLines": None,
                    "NextLink": {"EnhancedUrl": "?p=2"},
                }
            )
            return httpx.Response(
                200,
                text=f"<table-navigation initial-data-string='{nav}'></table-navigation>"
                + '<a href="/Vacancies/1/Description/1">A</a>',
            )
        return httpx.Response(200, text='<p>Pflege</p><a href="/Application/1">Jetzt bewerben</a>')

    jobs = _collect(
        "umantis", handle, board="https://jobs.example.ch/Jobs/All", location="Männedorf"
    )
    assert [row.title for row in jobs] == ["A", "B"]
    assert all(job.apply_url.endswith("/Application/1") for job in jobs)


def test_softgarden_reads_linked_data_and_rejects_incomplete_lists():
    url = "https://jobs.example.ch/jobs/51/Technology"

    def handler(request):
        if request.url.path != "/":
            assert str(request.url) == url
            return httpx.Response(200, text=_schema())
        listing = {
            "@graph": [{"@type": "ItemList", "numberOfItems": 1, "itemListElement": [{"url": url}]}]
        }
        return httpx.Response(
            200, text='<script type="application/ld+json">' + json.dumps(listing) + "</script>"
        )

    (job,) = _collect("softgarden", handler)
    assert (job.external_id, job.location) == ("51", "Dübendorf")
    with pytest.raises(ValueError, match="Incomplete Softgarden"):
        _collect("softgarden", lambda _: httpx.Response(200, text="<html>Maintenance</html>"))


def test_prospective_html_respects_pagination_and_rate_limit(monkeypatch):
    pauses = []
    monkeypatch.setattr(swiss, "_next_request", 0.0)
    monkeypatch.setattr(swiss.time, "sleep", pauses.append)
    monkeypatch.setattr(swiss.time, "monotonic", lambda: 10.0)
    seen = []

    def handle(request):
        if request.url.path == "/":
            offset = int(request.url.params.get("offset", 0))
            ident = f"{offset:036d}"
            pagination = '<a onclick="sendPagination(1)">next</a>' if not offset else ""
            return httpx.Response(
                200, text=f'<h1>2 Stellen</h1><a href="/jobs/{ident}">Koch</a>{pagination}'
            )
        seen.append(request.url.path)
        if request.url.path.endswith("0") and seen.count(request.url.path) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, text=_schema())

    jobs = _collect("prospective_html", handle)
    assert len(jobs) == 2
    assert len(seen) == 3
    assert max(pauses) >= 2
    assert all(not job.detail_error for job in jobs)


def test_dvinci_only_includes_swiss_locations():
    raw = {
        "id": 1,
        "position": "Account Manager",
        "jobPublicationURL": "https://jobs.example.ch/1",
        "applicationFormURL": "https://jobs.example.ch/1/apply",
        "startDate": "2026-11-01",
        "jobOpening": {
            "locations": [
                {"name": "Genève", "country": {"isoA2": "CH"}},
                {"name": "Berlin", "country": {"isoA2": "DE"}},
            ]
        },
        "profile": "Français",
        "tasks": "Gestion de comptes",
    }
    (job,) = _collect(
        "dvinci",
        lambda _: httpx.Response(200, json=[raw]),
        board="https://jobs.example.ch/list.json",
    )
    assert job.location == "Genève"
    assert job.description == "Gestion de comptes\nFrançais"
