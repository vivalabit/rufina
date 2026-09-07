from __future__ import annotations

import html
import json

import httpx
import pytest

from app.services.parsers.careers.common import Source
from app.services.parsers.careers.enterprise import collect
from app.services.parsers.companies.unisys_switzerland import SWITZERLAND_COUNTRY_FACET


def read(handler, platform, url="https://example.org/search/", **options):
    source = Source("employer", "Employer", url, "enterprise", dict(platform=platform, **options))
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        return collect(source, client)


def test_ubs_experienced_search_includes_translated_postings_and_multiple_pages():
    def handler(request):
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["siteId"] == 5012
            assert body["location"] == "Switzerland"
            key = str(body["pageNumber"])
            row = {
                "Link": f"https://jobs.ubs.com/posting?jobid={key}",
                "Questions": [
                    {"QuestionName": k, "Value": v}
                    for k, v in (
                        ("reqid", key),
                        ("formtext23", "Schweiz - Ostschweiz"),
                        ("jobtitle", "Beratung"),
                    )
                ],
            }
            return httpx.Response(200, json={"JobsCount": 2, "Jobs": {"Job": [row]}})
        if request.url.path == "/posting":
            key = request.url.params["jobid"]
            payload = {
                "Jobdetails": {
                    "Title": "Beratung",
                    "JobDetailQuestions": [
                        {"VerityZone": k, "AnswerValue": v}
                        for k, v in (
                            ("reqid", key),
                            ("formtext23", "Schweiz - Ostschweiz"),
                            ("formtext2", "Frauenfeld"),
                            ("jobdescription", "Aufgaben"),
                            ("formtext59", "Qualifikationen"),
                        )
                    ],
                }
            }
            return httpx.Response(
                200, text=f'<input id="preLoadJSON" value="{html.escape(json.dumps(payload))}">'
            )
        fields = {
            "EncryptedSession": "session",
            "KeywordCustomSolrFields": "title",
            "LocationCustomSolrFields": "location",
        }
        return httpx.Response(
            200, text=f'<input id="searchResults" value="{html.escape(json.dumps(fields))}">'
        )

    rows = read(handler, "ubs", "https://jobs.ubs.com/?partnerid=25008&siteid=5012")
    assert [row.external_id for row in rows] == ["1", "2"]
    assert "Frauenfeld" in rows[0].location
    assert "Qualifikationen" in rows[1].description


def test_migros_includes_subsidiaries_and_pagination_and_deduplicates():
    def handler(request):
        if request.url.path == "/search/":
            page = request.url.params.get("page", "1")
            return httpx.Response(
                200,
                text=f"""
                <li class="search-layout-list-item"><a href="/fr/job/filiale/emploi/{page}">Poste</a></li>
                <li class="search-layout-list-item"><a href="/de/job/filiale/job/{page}">Poste</a></li>
                <a href="?page=2">2</a>""",
            )
        schema = {
            "@type": "JobPosting",
            "title": "Poste",
            "description": "Overview",
            "jobLocation": {
                "address": {
                    "addressCountry": "CH",
                    "postalCode": "1211",
                    "addressLocality": "Genève",
                }
            },
            "hiringOrganization": {"name": "Filiale"},
        }
        return httpx.Response(
            200,
            text=f"""
            <script type="application/ld+json">{json.dumps(schema)}</script>
            <section id="tasks"><p>Reporting</p></section>""",
        )

    rows = read(handler, "migros")
    assert [r.external_id for r in rows] == ["1", "2"]
    assert rows[0].location == "1211 Genève"
    assert rows[1].company == "Filiale"
    assert "Reporting" in rows[1].description


def test_oracle_uses_tenant_location_id_and_includes_swiss_secondary_location():
    def handler(request):
        assert request.url.host == "example.oraclecloud.com"
        finder = request.url.params["finder"]
        assert "siteNumber=CX_77" in finder
        if request.url.path.endswith("Details"):
            row = {
                "Id": "70",
                "Title": "Operations",
                "ExternalDescriptionStr": "Summary",
                "ExternalQualificationsStr": "French",
            }
        else:
            assert "selectedLocationsFacet=908" in finder
            row = {
                "TotalJobsCount": 1,
                "Offset": 0,
                "requisitionList": [
                    {
                        "Id": "70",
                        "Title": "Operations",
                        "PrimaryLocationCountry": "FR",
                        "PrimaryLocation": "Paris",
                        "secondaryLocations": [{"CountryCode": "CH", "Name": "Bern"}],
                    }
                ],
            }
        return httpx.Response(200, json={"items": [row]})

    (job,) = read(
        handler, "oracle", board="https://example.oraclecloud.com/sites/CX_77/jobs?locationId=908"
    )
    assert job.url.endswith("/sites/CX_77/job/70")
    assert "Bern" in job.location and "French" in job.description


def test_workday_derives_nested_facet_and_paginates_without_subsequent_total():
    def handler(request):
        assert request.url.path.startswith("/wday/cxs/company/Site/")
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "jobPostingInfo": {
                        "location": "London",
                        "additionalLocations": ["Zürich"],
                        "jobDescription": "Full job description",
                    }
                },
            )
        body = json.loads(request.content)
        if not body["appliedFacets"]:
            return httpx.Response(
                200,
                json={
                    "total": 100,
                    "facets": [
                        {
                            "facetParameter": "group",
                            "values": [
                                {
                                    "facetParameter": "custom_country",
                                    "values": [{"id": SWITZERLAND_COUNTRY_FACET}],
                                }
                            ],
                        }
                    ],
                },
            )
        assert body["appliedFacets"] == {"custom_country": [SWITZERLAND_COUNTRY_FACET]}
        n = body["offset"]
        return httpx.Response(
            200,
            json={
                "total": 2 if not n else 0,
                "jobPostings": [{"externalPath": f"/job/UK/Role_{n}", "title": "Design"}],
            },
        )

    rows = read(handler, "workday", board="https://company.wd1.myworkdayjobs.com/en-US/Site")
    assert len(rows) == 2
    assert rows[1].location == "London; Zürich"


def test_workday_rate_limit_does_not_become_an_empty_success():
    with pytest.raises(httpx.HTTPStatusError):
        read(lambda request: httpx.Response(429, headers={"Retry-After": "60"}), "workday")


def test_sap_unified_localizes_filters_and_keeps_all_description_sections():
    def handler(request):
        if request.method == "POST":
            body = json.loads(request.content)
            assert request.headers["x-csrf-token"] == "csrf"
            assert body["facetFilters"] == {"jobLocationCountry": ["Schweiz"]}
            n = body["pageNumber"]
            return httpx.Response(
                200,
                json={
                    "totalJobs": 2,
                    "jobSearchResult": [
                        {
                            "response": {
                                "id": str(n + 1),
                                "brandUrl": "wincasa" if n else "default",
                                "unifiedStandardTitle": "Analyst",
                                "unifiedUrlTitle": "Analyst",
                                "supportedLocales": ["de_DE"],
                                "jobLocationShort": ["Zug<br/>"],
                            }
                        }
                    ],
                },
            )
        if request.url.path == "/search/":
            return httpx.Response(200, text='<script>var CSRFToken = "csrf";</script>')
        assert request.url.path == "/job/Analyst/1-de_DE/"
        return httpx.Response(
            200,
            text="""<span itemprop="description">Tasks</span>
            <span itemprop="description">Skills</span><a href="/apply" class="dialogApplyBtn">Apply</a>""",
        )

    (job,) = read(handler, "successfactors", locales=["de_DE"], exclude_brands=["wincasa"])
    assert job.description == "Tasks\nSkills"
    assert job.location == "Zug" and job.apply_url == "https://example.org/apply"


def test_sap_classic_no_results_ignores_global_recommendations():
    text = '<div id="noresults">No jobs</div><a class="jobTitle-link" href="/job/global/14">Elsewhere</a>'
    assert read(lambda req: httpx.Response(200, text=text), "successfactors", country="CH") == []


def test_sap_tiles_use_offsets_and_do_not_repeat_mobile_links():
    def handler(request):
        if request.url.path == "/search/":
            assert request.url.params["locationsearch"] == "Switzerland"
            n = int(request.url.params["startrow"]) + 1
            return httpx.Response(
                200,
                text=f"""
                <script>jobRecordsFound: parseInt("2")</script>
                <li class="job-tile"><a class="jobTitle-link" href="/job/Analyst/{n}">Analyst</a>
                <a class="jobTitle-link" href="/job/Analyst/{n}">Analyst</a></li>""",
            )
        return httpx.Response(
            200,
            text='<meta itemprop="addressLocality" content="Hinwil"><p itemprop="description">Skills</p>',
        )

    rows = read(handler, "successfactors", country="CH")
    assert [job.external_id for job in rows] == ["1", "2"]
    assert rows[0].location == "Hinwil"


def test_city_portal_uses_job_descriptions_instead_of_sap_title_stub():
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(
                200,
                text="""<stzh-search api="/stzh/search" variant="default">
                <input type="hidden" name="lang" value="de"></stzh-search>""",
            )
        if request.url.path == "/stzh/search":
            assert request.url.params["lang"] == "de"
            return httpx.Response(
                200,
                json={
                    "meta": {"total": 1},
                    "results": [{"heading": "Nurse", "href": "/jobs/de/job-12.html?filter=abc"}],
                },
            )
        return httpx.Response(
            200,
            text="""<stzh-pagecontent><stzh-richtext>Hospital role</stzh-richtext>
            <stzh-cta label="Bewerben" href="https://apply.example/12"></stzh-cta></stzh-pagecontent>""",
        )

    (job,) = read(handler, "zurich", board="https://city.example/")
    assert job.url == "https://city.example/jobs/de/job-12.html"
    assert job.description == "Hospital role" and job.apply_url == "https://apply.example/12"


def test_phenom_refines_by_country_and_uses_public_details():
    def handler(request):
        if request.url.path.endswith("/search-results"):
            return httpx.Response(
                200,
                text="""<script>var phApp = phApp || {
                "refNum":"EXAMPLE","country":"global","locale":"en_global"};</script>""",
            )
        if request.url.path == "/widgets":
            body = json.loads(request.content)
            assert body["selected_fields"] == {"country": ["Switzerland"]}
            assert body["refNum"] == "EXAMPLE" and body["jobs"]
            return httpx.Response(
                200,
                json={
                    "refineSearch": {
                        "status": 200,
                        "hits": 1,
                        "totalHits": 1,
                        "data": {
                            "jobs": [
                                {
                                    "jobSeqNo": "sw1",
                                    "multi_location": ["Rome, Italy", "Bern, Switzerland"],
                                }
                            ]
                        },
                    }
                },
            )
        assert request.url.path.endswith("/job/sw1")
        data = {
            "jobDetail": {
                "status": 200,
                "data": {
                    "job": {"jobSeqNo": "sw1", "title": "Sales", "description": "Manage accounts"}
                },
            }
        }
        return httpx.Response(
            200, text=f"phApp.ddo = {json.dumps(data)}; phApp.experimentData = [];"
        )

    (job,) = read(handler, "phenom", "https://careers.example/global/en/search-results")
    assert job.location == "Bern, Switzerland"
    assert job.title == "Sales" and job.description == "Manage accounts"


def test_tata_uses_display_id_and_only_swiss_locations_across_pages():
    def handler(request):
        if request.url.path.endswith("/workspaceId"):
            assert request.url.params["domain"] == "example.org"
            return httpx.Response(200, text="workspace")
        number = request.url.params["page"]
        assert request.headers["workspaceid"] == "workspace"
        return httpx.Response(
            200,
            json={
                "total": 2,
                "entities": [
                    {
                        "workspaceId": "workspace",
                        "jobTitle": "Technician",
                        "displayId": number,
                        "jobLocation": [
                            {
                                "countryCode": "IND" if number == "1" else "CHE",
                                "fqLocationName": "Zug",
                            }
                        ],
                        "jobDescription": "Network support",
                    }
                ],
            },
        )

    (job,) = read(handler, "tata")
    assert job.location == "Zug" and job.url == "https://example.org/jobs/2"


def test_sap_unrecognized_page_is_not_reported_as_a_valid_empty_site():
    with pytest.raises(ValueError, match="Missing SuccessFactors search"):
        read(lambda req: httpx.Response(200, text="<html>Try again later</html>"), "successfactors")


def test_workday_preconfigured_country_facet_rejects_an_ignored_filter():
    def handler(request):
        data = json.loads(request.content)
        assert data["appliedFacets"] == {"locationCountry": [SWITZERLAND_COUNTRY_FACET]}
        return httpx.Response(
            200,
            json={
                "total": 5,
                "facets": [
                    {
                        "facetParameter": "locationCountry",
                        "values": [{"id": SWITZERLAND_COUNTRY_FACET, "count": 2}],
                    }
                ],
            },
        )

    with pytest.raises(ValueError, match="unverified Swiss"):
        read(handler, "workday", country_facet="locationCountry")
