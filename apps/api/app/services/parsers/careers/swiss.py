"""Readers for Swiss career centers and embedded employer boards."""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Lock
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html

from . import swiss_boards
from .common import Source, Vacancy, clean_text, swiss_location

_prospective_lock = Lock()
_next_request = 0.0


def _prospective_page(client: httpx.Client, url: str) -> httpx.Response:
    """Prospective rate limits detail requests across employer domains."""
    global _next_request
    for attempt in range(3):
        with _prospective_lock:
            delay = _next_request - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            _next_request = time.monotonic() + 0.8
        response = client.get(url)
        if response.status_code != 429:
            break
        retry = response.headers.get("retry-after", "")
        wait = int(retry) if retry.isdigit() else 2 ** (attempt + 1)
        if wait > 30:
            break
        with _prospective_lock:
            _next_request = max(_next_request, time.monotonic() + wait)
    return response.raise_for_status()


def _get(client: httpx.Client, url: str, **kwargs) -> httpx.Response:
    return client.get(url, **kwargs).raise_for_status()


def _text(value: str | None) -> str:
    return " ".join(clean_text(value).replace("\u200b", "").split())


def _html(node: html.HtmlElement) -> str:
    return html.tostring(node, encoding="unicode", with_tail=False)


def _details(
    client: httpx.Client, records: list[Vacancy], reader, *, prospective=False
) -> list[Vacancy]:
    """Keep valid listings if one ad has expired while walking the catalog."""
    if not records:
        return []

    def fetch(record: Vacancy) -> Vacancy | None:
        try:
            response = (
                _prospective_page(client, record.url) if prospective else _get(client, record.url)
            )
            result = reader(record, html.document_fromstring(response.text))
            if result and not clean_text(result.description):
                raise ValueError("Missing job description")
            return result
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
            return replace(record, detail_error=str(exc))

    with ThreadPoolExecutor(max_workers=min(4, len(records))) as pool:
        results = list(pool.map(fetch, records))
    if all(row and row.detail_error for row in results):
        raise ValueError(f"Could not read any job details: {results[0].detail_error}")
    return [row for row in results if row is not None]


def _apply_url(doc: html.HtmlElement) -> str | None:
    for anchor in doc.xpath("//a[@href]"):
        href = anchor.get("href")
        if href.startswith("https://") and (
            re.search(
                r"/ats/?$|[?&]af=1\b|/index\.html\?cid=|/application-process/|career_ns=job_application|/applyonline/",
                href,
            )
            or _text(anchor.text_content()).lower() in {"jetzt bewerben", "apply now"}
        ):
            return href
    return None


def _schemas(doc: html.HtmlElement):
    for block in doc.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            items = json.loads(block, strict=False)
        except ValueError:
            continue
        if isinstance(items, dict):
            items = items.get("@graph", [items])
        if isinstance(items, list):
            yield from (item for item in items if isinstance(item, dict))


def _posting(record: Vacancy, doc: html.HtmlElement) -> Vacancy | None:
    item = next((i for i in _schemas(doc) if i.get("@type") == "JobPosting"), None)
    if not item:
        raise ValueError("Missing JobPosting")
    places = item.get("jobLocation") or []
    locations = []
    for place in places if isinstance(places, list) else [places]:
        address = place.get("address") or {}
        country = address.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        if country and not swiss_location(country):
            continue
        city = address.get("addressLocality") or address.get("addressRegion") or country
        if city:
            locations.append(city)
    if places and not locations:
        return None
    employment = item.get("employmentType")
    return replace(
        record,
        title=_text(item.get("title")) or record.title,
        location=", ".join(dict.fromkeys(locations)) or record.location,
        description=item.get("description") or "",
        apply_url=_apply_url(doc),
        posted_at=item.get("datePosted"),
        employment_type=", ".join(employment) if isinstance(employment, list) else employment,
    )


def _softgarden(source: Source, client: httpx.Client) -> list[Vacancy]:
    doc = html.fromstring(_get(client, source.url).text)
    items = next((s for s in _schemas(doc) if s.get("@type") == "ItemList"), None)
    if not items or len(items["itemListElement"]) != items["numberOfItems"]:
        raise ValueError("Incomplete Softgarden job list")
    rows = []
    for job in items["itemListElement"]:
        url = job["url"]
        if urlsplit(url).netloc != urlsplit(source.url).netloc or "/jobs/" not in url:
            raise ValueError("Invalid Softgarden detail link")
        rows.append(Vacancy("", url, "", "", external_id=url.split("/jobs/")[1].split("/")[0]))
    return _details(client, rows, _posting)


def _board(source: Source, client: httpx.Client) -> list[Vacancy]:
    """Refline's listAll includes jobs hidden by the initial search form's filters."""
    platform = source.options["platform"]
    url = source.options.get("board", source.url)
    if platform == "refline":
        url = (
            f"https://apply.refline.ch/{source.options['code']}/search.html?form.buttons.listAll=1"
        )
    rows: dict[str, Vacancy] = {}
    offset = 0
    total = None
    while True:
        page_url = httpx.URL(url).copy_merge_params({"offset": offset}) if offset else url
        response = _get(client, page_url)
        doc = html.document_fromstring(response.text)
        if not offset:
            counts = doc.xpath('//*[contains(@class, "jobs-total")]//span/text()|//h1/text()')
            for value in counts:
                if count := re.fullmatch(r"\s*(\d+)\s*(?:Stellen|Jobs)?\s*", value):
                    total = int(count[1])
                    break
        for anchor in doc.xpath("//a[@href]"):
            href = urljoin(str(response.url), anchor.get("href"))
            parsed = urlsplit(href)
            if parsed.scheme != "https":
                continue
            if platform == "refline":
                match = re.fullmatch(
                    rf"/{source.options['code']}/(\d+)/pub/\d+(?:/index\.html|/)?",
                    parsed.path,
                )
            elif platform == "winterthur":
                match = re.fullmatch(r"yid=(\d+)", parsed.query)
            else:
                match = re.search(r"/([a-f0-9-]{36})/?$", parsed.path)
            if match and parsed.hostname == response.url.host:
                title = _text(anchor.get("title") or anchor.text_content())
                location = anchor.xpath(
                    './/span[@class="location" or @class="place-of-work"]/text()'
                )
                rows.setdefault(
                    match[1],
                    Vacancy(
                        title,
                        href,
                        _text(" ".join(location)) or source.options.get("location", ""),
                        "",
                        external_id=match[1],
                    ),
                )
        offsets = {
            int(m[1])
            for onclick in doc.xpath("//*[@onclick]/@onclick")
            if (m := re.search(r"sendPagination\((\d+)\)", onclick)) and int(m[1]) > offset
        }
        if not offsets:
            break
        offset = min(offsets)
    if total is not None and len(rows) != total:
        raise ValueError(f"{source.name}: collected {len(rows)} of {total} vacancies")
    if (
        not rows
        and total != 0
        and not re.search(
            r"keine (?:offenen )?(?:Stellen|Angebote)|no (?:open )?(?:positions|jobs|vacancies)",
            doc.text_content(),
            re.IGNORECASE,
        )
    ):
        raise ValueError(f"Missing job list for {source.name}")
    return _details(
        client, list(rows.values()), _posting, prospective=platform == "prospective_html"
    )


def _join_data(doc: html.HtmlElement) -> dict:
    return json.loads(doc.get_element_by_id("island-page-data").text)["pageData"]


def _join_detail(record: Vacancy, doc: html.HtmlElement) -> Vacancy | None:
    job = _join_data(doc)["job"]
    if not job or str(job["id"]) != record.external_id or job["status"] != "ONLINE":
        raise ValueError("JOIN vacancy is no longer available")
    if (job.get("country") or {}).get("iso3166") != "CH":
        return None
    return replace(
        record,
        location=(job.get("city") or {}).get("cityName") or record.location,
        description=job["description"],
        posted_at=job.get("createdAt"),
        apply_url=next(
            (u for u in doc.xpath("//a/@href") if u.startswith(record.url + "/apply/")), None
        ),
    )


def _join(source: Source, client: httpx.Client) -> list[Vacancy]:
    base = f"https://join.com/companies/{source.options['code']}"
    records = {}
    page = 1
    while True:
        data = _join_data(html.fromstring(_get(client, base, params={"page": page}).text))
        jobs = data["jobs"]
        paging = jobs["pagination"]
        if paging["page"] != page:
            raise ValueError("Invalid JOIN pagination")
        for job in jobs["items"]:
            country = (job.get("country") or {}).get("iso3166")
            if country and country != "CH":
                continue
            # idParam changes on reposts, while the numeric id is a stable public URL.
            key = str(job["id"])
            records[key] = Vacancy(
                title=_text(job["title"]),
                url=f"{base}/{key}",
                location=(job.get("city") or {}).get("cityName") or "Switzerland",
                description="",
                external_id=key,
                employment_type=(job.get("employmentType") or {}).get("name"),
            )
        if page >= paging["pageCount"]:
            break
        page += 1
    return _details(client, list(records.values()), _join_detail)


def _solique_detail(record: Vacancy, doc: html.HtmlElement) -> Vacancy:
    # Some templates render a second complete copy for mobile.
    for duplicate in doc.xpath('//*[@id="wrapper-mobile"]|//noscript|//style|//script'):
        duplicate.drop_tree()
    return replace(record, description=_html(doc.body), apply_url=_apply_url(doc))


def _solique(source: Source, client: httpx.Client) -> list[Vacancy]:
    base = source.options.get("board", source.url)
    rows = []
    if source.options.get("format") == "uster":
        for item in _get(client, urljoin(base, "api/v1/data/")).json()["jobs"]:
            rows.append(
                Vacancy(
                    _text(item["title"]["value"]),
                    urljoin(base, item["link"]),
                    source.options["location"],
                    "",
                    external_id=str(item["title"]["id"]),
                )
            )
    elif source.options.get("format") == "html":
        doc = html.fromstring(_get(client, base).text)
        for node in doc.cssselect(".job"):
            if not swiss_location(node.cssselect(".job-country")[0].text_content()):
                continue
            anchor = node.cssselect(".job-title a")[0]
            url = urljoin(base, anchor.get("href"))
            rows.append(
                Vacancy(
                    _text(anchor.text_content()),
                    url,
                    _text(node.cssselect(".job-location")[0].text_content()),
                    "",
                    external_id=url.rsplit("--", 1)[-1],
                )
            )
        if not doc.cssselect(".job") and "No jobs" not in doc.text_content():
            raise ValueError("Missing Solique jobs")
    else:
        payload = _get(client, urljoin(base, "api/json/")).json()
        for job in payload["jobs"]:
            key = job["sPublicationId"]
            rows.append(
                Vacancy(
                    title=_text(job["jobtitle"]),
                    url=urljoin(base, f"job/details/{key}/"),
                    location=job.get("location")
                    or job.get("city")
                    or source.options.get("location", ""),
                    description="",
                    external_id=key,
                    posted_at=job.get("startDate"),
                )
            )
    return _details(client, rows, _solique_detail)


def _abacus(source: Source, client: httpx.Client) -> list[Vacancy]:
    api = "https://api.jobportal.abaservices.ch/api"
    portal_id = source.options.get("portal_id")
    if not portal_id:
        board = (
            source.options.get("board")
            or f"https://app.jobportal.abaservices.ch/job-overview/{source.options['code']}"
        )
        portal_id = _get(client, f"{api}/portal/variables", params={"path": board}).json()[
            "jobPortalId"
        ]
    jobs = _get(
        client,
        f"{api}/publication/publications",
        params={"job-portal-id": portal_id},
    ).json()
    sections = ("Introduction", "Tasks", "Requirements", "Benefits", "Closure", "Contact")
    return [
        Vacancy(
            title=_text(job["JobTitle"]),
            url=job["PublicationUrlAbacusJobPortal"],
            location=job["PlaceOfWorkCity"],
            description="\n".join(job.get(k) or "" for k in sections),
            apply_url=job.get("ApplicationUrl"),
            posted_at=job.get("PublicationStartDate"),
            external_id=job["PublicationId"],
        )
        for job in jobs
        if swiss_location(job.get("PlaceOfWorkCountry") or job["PlaceOfWorkCity"])
    ]


def collect(source: Source, client: httpx.Client) -> list[Vacancy]:
    readers = {
        "join": _join,
        "abacus": _abacus,
        "solique": _solique,
        "refline": _board,
        "winterthur": _board,
        "prospective_html": _board,
        "prospective": _prospective,
        "softgarden": _softgarden,
        "umantis": swiss_boards.umantis,
        "dvinci": swiss_boards.dvinci,
    }
    return readers.get(source.options["platform"], swiss_boards.custom)(source, client)


def _prospective_detail(record: Vacancy, doc: html.HtmlElement) -> Vacancy | None:
    # fenaco omits the tasks and qualifications from both the feed and JSON-LD
    # for some brands. These sections are still rendered in the public ad.
    sections = doc.xpath('//*[@id="tasks" or @id="skills"]')
    if sections:
        body = "\n".join(_html(node) for node in sections)
        return replace(record, description=body + "\n" + record.description)
    posting = _posting(record, doc)
    if posting and len(clean_text(record.description)) > len(clean_text(posting.description)):
        return record
    return posting


def _prospective_jobs(source: Source, client: httpx.Client) -> list[dict]:
    endpoint = source.options.get("board")
    if not endpoint:
        endpoint = f"https://ohws.prospective.ch/public/v1/medium/{source.options['code']}/jobs"
    # A large page avoids overlap when records share a publication timestamp.
    # If the board caps page sizes, walk by actual offsets and check stable IDs.
    rows = {}
    for _ in range(2):
        offset = 0
        while True:
            params = {"lang": "de", "offset": offset, "limit": 5000}
            data = _get(client, endpoint, params=params).json()
            total = data["total"]
            jobs = data["jobs"]
            if data["offset"] != offset or not jobs and offset < total:
                raise ValueError(f"Invalid Prospective page at offset {offset}")
            rows.update((job["viewkey"], job) for job in jobs)
            offset += len(jobs)
            if offset >= total:
                break
        if len(rows) == total:
            return list(rows.values())
    raise ValueError(f"{source.name}: collected {len(rows)} of {total} Prospective vacancies")


def _prospective(source: Source, client: httpx.Client) -> list[Vacancy]:
    records, incomplete = [], []
    for job in _prospective_jobs(source, client):
        if source.options.get("brand") and source.options["brand"] not in job["attributes"].get(
            "5", []
        ):
            continue
        fields = job["szas"]
        country = fields.get("sza_location.country") or fields.get("sza_workplace.country")
        if country and not swiss_location(country):
            continue
        location = (
            fields.get("sza_location.city")
            or fields.get("sza_workplace.city")
            or fields.get("sza_location")
            or fields.get("sza_workplace")
            or country
        )
        if not country and not swiss_location(location or ""):
            # Some feeds give a shop name or a city with a canton suffix.
            attributes = job.get("attributes") or {}
            region = attributes.get(source.options.get("region_field")) or []
            if not swiss_location(", ".join(region)) and not swiss_location(
                fields.get("sza_location", "")
            ):
                continue
        keys = [
            "sza_introduction",
            "sza_tasks",
            "sza_requirements",
            "sza_benefits",
            *sorted(k for k in fields if re.fullmatch(r"sza_benefits_\d+", k)),
            "sza_company_profil",
            "sza_application",
        ]
        description = "\n".join(dict.fromkeys(fields[k] for k in keys if fields.get(k)))
        key = job["viewkey"]
        apply = fields.get("sza_apply_link") or ""
        record = Vacancy(
            title=_text(job["title"]),
            url=job["links"]["directlink"],
            location=_text(location),
            description=description,
            apply_url=apply
            if apply.startswith("https://")
            else f"https://ohws.prospective.ch/public/v1/redirect/{key}/ats/",
            external_id=key,
            posted_at=job.get("start_date"),
            employment_type=fields.get("sza_employment_type") or fields.get("sza_pensum"),
        )
        if fields.get("sza_tasks") or fields.get("sza_requirements"):
            records.append(record)
        else:
            incomplete.append(record)
    return records + _details(client, incomplete, _prospective_detail, prospective=True)
