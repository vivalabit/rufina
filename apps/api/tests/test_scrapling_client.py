"""The live connection must never fall back to a different HTTP backend."""

from types import SimpleNamespace

import httpx
import pytest
from curl_cffi.requests.exceptions import Timeout
from scrapling import Selector
from scrapling.fetchers import DynamicFetcher

from app.services.parsers.careers.common import document
from app.services.parsers.scrapling_client import ScraplingClient, ScraplingTransport
from app.services.vacancy_search import canonical_job_url

BASE = "https://example.org"


@pytest.fixture
def session(monkeypatch):
    seen = []

    class FakeSession:
        def __init__(self, **opts):
            assert opts["follow_redirects"] is False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            seen.append("closed")

        def get(self, url, **kwargs):
            seen.append((url, kwargs))
            if url.endswith("/slow"):
                raise Timeout("deadline")
            if url.endswith("/old"):
                return SimpleNamespace(status=302, headers={"Location": "/new"}, body=b"")
            if url.endswith(".pdf"):
                return SimpleNamespace(
                    status=200,
                    headers={"Content-Encoding": "gzip", "Content-Length": "2"},
                    body=b"%PDF-1.4\x00\xff",
                )
            result = Selector("<article>Zürich</article>", url=url)
            result.status = 200
            result.headers = {"X-Title": "Zürich – Open jobs"}
            return result

        def post(self, url, **kwargs):
            seen.append((url, kwargs))
            return SimpleNamespace(status=200, headers={}, body=b'{"total": 3}')

    monkeypatch.setattr("scrapling.fetchers.FetcherSession", FakeSession)
    return seen


def test_scrapling_session_is_used_for_get_post_redirects_and_binary_attachments(session):
    with ScraplingClient(follow_redirects=True, timeout=23) as client:
        assert isinstance(client._transport, ScraplingTransport)
        page = client.get(BASE + "/old")
        assert str(page.url) == BASE + "/new"
        assert page.headers["x-title"] == "Zürich – Open jobs"
        assert document(page) is page.scrapling._root
        assert page.scrapling.css("article::text").get() == "Zürich"
        data = client.post(BASE + "/api", params={"city": "Zürich"}, json={"limit": 20})
        assert data.json() == {"total": 3}
        url, options = session[-1]
        assert url.endswith("?city=Z%C3%BCrich")
        assert options["data"] == b'{"limit":20}'
        assert options["timeout"] == 23
        assert options["headers"]["content-type"] == "application/json"
        assert client.get(BASE + "/notice.pdf").content == b"%PDF-1.4\x00\xff"
        assert client.head(BASE + "/notice.pdf").content == b""
    assert session[-1] == "closed"


def test_no_native_http_retry_after_scrapling_error(session):
    with ScraplingClient() as client:
        with pytest.raises(httpx.ReadTimeout):
            client.get(BASE + "/slow")
        with pytest.raises(httpx.UnsupportedProtocol):
            client.delete(BASE + "/jobs")
    assert len(session) == 2


def test_dynamic_uses_scrapling_browser(monkeypatch):
    def render(url, **options):
        assert options["wait"] == 125
        assert options["timeout"] == 17000
        return SimpleNamespace(
            status=200, body=b"Dynamic catalog", headers={}, url=url + "/rendered"
        )

    monkeypatch.setattr(DynamicFetcher, "fetch", render)
    with ScraplingClient(timeout=17) as client:
        result = client.dynamic(BASE, wait=125)
        assert result.text == "Dynamic catalog"
        assert result.url == BASE + "/rendered"


def test_fragment_ids_distinguish_pi_asp_and_tocco_ads_without_tracking_data():
    board = "https://srschul.pi-asp.de/bewerber-web/?lang=DS#position,id="
    first = board + "661c90ae-3620-442f-9a4b-d6635b2ef642"
    second = board + "bcfe3ebb-22a8-40c0-9515-9ec1d386118e"
    assert canonical_job_url(first + ",popup=y") == canonical_job_url(first)
    assert canonical_job_url(first) != canonical_job_url(second)
    tocco = "https://www.tocco.ch/Unternehmen/Stellen#detail&key="
    assert canonical_job_url(tocco + "12&name=Role") == canonical_job_url(tocco + "12")
    assert canonical_job_url(tocco + "12") != canonical_job_url(tocco + "13")
    assert canonical_job_url("https://example.org/#detail&key=13") == "https://example.org"


def test_salesforce_ads_have_distinct_vacancy_numbers():
    url = "https://example.my.salesforce-sites.com/recruit/fRecruit__ApplyJob?vacancyNo="
    assert canonical_job_url(url + "VN1") != canonical_job_url(url + "VN2")
