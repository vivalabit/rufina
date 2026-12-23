import json
from types import SimpleNamespace

import httpx
import pytest

from app.services.parsers.careers import enterprise
from app.services.parsers.careers.common import Source
from app.services.parsers.scrapling_client import ScraplingClient


def _read(source, handler):
    with ScraplingClient(transport=httpx.MockTransport(handler)) as client:
        return enterprise.collect(source, client)


def _nvidia():
    return Source(
        "nvidia",
        "NVIDIA",
        "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite",
        "enterprise",
        {
            "platform": "workday",
            "country_facet": "locationHierarchy1",
            "country_value": "tenant-ch",
            "request_interval": 1.5,
        },
    )


def _listing(offset, country):
    return {
        "total": 2 if not offset else 0,
        "facets": [
            {
                "facetParameter": "locationHierarchy1",
                "values": [{"id": "tenant-ch", "descriptor": country, "count": 2}],
            }
        ],
        "jobPostings": [{"externalPath": f"/job/London/Engineer_{offset}", "title": "Engineer"}],
    }


def test_custom_country_filter_covers_pagination_and_paces_all_workday_requests(monkeypatch):
    delays = []
    clock = SimpleNamespace(monotonic=lambda: sum(delays), sleep=delays.append)
    monkeypatch.setattr(enterprise, "time", clock)

    def handler(request):
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["appliedFacets"] == {"locationHierarchy1": ["tenant-ch"]}
            return httpx.Response(200, json=_listing(body["offset"], "Switzerland"))
        info = {
            "location": "London",
            "additionalLocations": ["Switzerland, Zurich"],
            "jobDescription": "Full description",
        }
        return httpx.Response(200, json={"jobPostingInfo": info})

    rows = _read(_nvidia(), handler)
    assert len(rows) == 2
    assert delays == [1.5, 1.5, 1.5]
    assert all("Switzerland, Zurich" in row.location for row in rows)


def test_wrong_country_returned_for_tenant_specific_id_is_rejected():
    with pytest.raises(ValueError, match="unverified Swiss country"):
        _read(_nvidia(), lambda request: httpx.Response(200, json=_listing(0, "Austria")))


def test_packsys_omits_unsolicited_and_foreign_posts_before_loading_details():
    source = Source(
        "packsys_global",
        "PackSys Global",
        "https://jobs.brueckner-group.com/packsysglobal/go/Jobs-Packsys-Global/9695001/",
        "enterprise",
        {
            "platform": "successfactors",
            "locales": ["en_US", "de_DE"],
            "filter": "all",
            "detail_workers": 1,
        },
    )
    visits = []

    def handler(request):
        if request.method == "POST":
            items = [
                ("133", "General Application", "Rüti, Switzerland"),
                ("3978", "SAP Inhouse Consultant", "Rüti, Switzerland"),
                ("4098", "Technician", "Munich, Germany"),
            ]
            records = [
                {
                    "response": {
                        "id": key,
                        "brandUrl": "packsysglobal",
                        "unifiedStandardTitle": title,
                        "unifiedUrlTitle": title.replace(" ", "-"),
                        "jobLocationShort": [location],
                        "supportedLocales": ["en_US"],
                    }
                }
                for key, title, location in items
            ]
            return httpx.Response(200, json={"totalJobs": 3, "jobSearchResult": records})
        if request.url.params.get("locale"):
            return httpx.Response(200, text='<script>var CSRFToken = "csrf";</script>')
        visits.append(request.url.path)
        return httpx.Response(200, text='<p itemprop="description">SAP skills</p>')

    (row,) = _read(source, handler)
    assert visits == ["/packsysglobal/job/SAP-Inhouse-Consultant/3978-en_US/"]
    assert row.description == "SAP skills"
    assert row.location == "Rüti, Switzerland"
