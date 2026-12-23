"""Public employer boards with structured vacancy feeds."""

import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree, html

from . import _OPEN_APPLICATION
from .common import Source, Vacancy, document, swiss_location


def _fetch(client: httpx.Client, url: str | httpx.URL) -> httpx.Response:
    response = client.get(url)
    response.raise_for_status()
    return response


def _rows(data: Any, key: str | None = None) -> list[dict]:
    rows = data
    if key:
        rows = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
        raise ValueError(f"Expected an array of vacancy records in {key or 'the response'}")
    return rows


def _join(*parts: str | None, sep: str = " / ") -> str:
    return sep.join(dict.fromkeys(p.strip() for p in parts if p and p.strip()))


def _address(place: dict) -> str:
    country = place.get("country") or place.get("addressCountry") or place.get("countryCode")
    if isinstance(country, dict):
        country = country.get("name")
    if country and len(country) == 2:
        country = country.upper()
    city = place.get("city") or place.get("addressLocality")
    region = place.get("region") or place.get("addressRegion") or place.get("state")
    return _join(city or region, country, sep=", ")


def _ashby_location(place: dict) -> str:
    label = place.get("location") or ""
    address = _address((place.get("address") or {}).get("postalAddress") or {})
    if not label or label.casefold() in address.casefold():
        return address
    if not address or address.casefold() in label.casefold():
        return label
    return f"{label} ({address})"


def _ashby(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    for job in _rows(_fetch(client, url).json(), "jobs"):
        if job.get("isListed") is False:
            continue
        places = [job, *(job.get("secondaryLocations") or [])]
        # Use the country on every address before the shared place-name filter.
        # Bellevue, Washington, for instance, has a namesake in Geneva.
        countries = {
            ((place.get("address") or {}).get("postalAddress") or {}).get("addressCountry")
            for place in places
        }
        if (
            all(countries)
            and not any(
                c.casefold() in {"switzerland", "schweiz", "suisse", "svizzera", "ch", "che"}
                for c in countries
            )
            and not any(
                re.search(
                    r"\b(?:Z[üu]rich|Switzerland|Schweiz)\b", p.get("location") or "", re.IGNORECASE
                )
                for p in places
            )
        ):
            continue
        yield Vacancy(
            title=job["title"],
            url=job["jobUrl"],
            location=_join(*map(_ashby_location, places)),
            description=job.get("descriptionHtml") or job["descriptionPlain"],
            apply_url=job.get("applyUrl"),
            external_id=job["id"],
            posted_at=job.get("publishedAt"),
            employment_type=job.get("employmentType"),
        )


def _greenhouse(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    data = _fetch(client, httpx.URL(url).copy_set_param("content", "true")).json()
    jobs = _rows(data, "jobs")
    if data.get("meta", {}).get("total", len(jobs)) > len(jobs):
        raise ValueError("Incomplete Greenhouse job board")
    for job in jobs:
        if job["title"].strip().casefold() == "internal referral program":
            continue
        location = (job.get("location") or {}).get("name") or ""
        # Some boards use CH for China as well as Switzerland. A fully qualified
        # country name takes precedence over an ambiguous prefix or city.
        location = re.sub(r"\bCH\s*-\s*(?=[^;/]*\bChina\b)", "", location, flags=re.IGNORECASE)
        offices = []
        for office in job.get("offices") or []:
            name = office.get("name") or ""
            address = office.get("location") or ""
            if name and name.casefold() not in (location + " " + address).casefold():
                offices.append(name)
            if address and address.casefold() not in location.casefold():
                offices.append(address)
        yield Vacancy(
            title=job["title"],
            url=job["absolute_url"],
            location=_join(location, *offices),
            description=job["content"],
            external_id=str(job["id"]),
            posted_at=job.get("first_published"),
        )


def _lever(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    for job in _rows(_fetch(client, url).json()):
        categories = job.get("categories") or {}
        locations = _join(categories.get("location"), *(categories.get("allLocations") or []))
        sections = [job.get("description") or job.get("descriptionPlain")]
        for section in job.get("lists") or []:
            sections.extend((section.get("text"), section.get("content")))
        sections.append(job.get("additional") or job.get("additionalPlain"))
        created = job.get("createdAt")
        yield Vacancy(
            title=job["text"],
            url=job["hostedUrl"],
            location=locations or job.get("country") or "",
            description=_join(*sections, sep="\n"),
            apply_url=job.get("applyUrl"),
            external_id=job["id"],
            posted_at=datetime.fromtimestamp(created / 1000, UTC).isoformat() if created else None,
            employment_type=categories.get("commitment"),
        )


def _workable(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    data = _fetch(client, httpx.URL(url).copy_set_param("details", "true")).json()
    # Workable can repeat the same shortcode once per office. Group before
    # deduplicating by URL so all locations survive the Swiss filter.
    jobs: dict[str, dict] = {}
    locations: dict[str, list[str]] = {}
    for job in _rows(data, "jobs"):
        code = job["shortcode"]
        jobs.setdefault(code, job)
        locations.setdefault(code, []).extend(map(_address, job.get("locations") or [job]))
    for code, job in jobs.items():
        yield Vacancy(
            title=job["title"],
            url=job["url"],
            location=_join(*locations[code]),
            description=job["description"],
            apply_url=job.get("application_url"),
            company=data.get("name"),
            external_id=code,
            posted_at=job.get("published_on"),
            employment_type=job.get("employment_type"),
        )


def _recruitee(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    for job in _rows(_fetch(client, url).json(), "offers"):
        if job.get("status", "published") != "published":
            continue
        locations = _join(*map(_address, job.get("locations") or []))
        yield Vacancy(
            title=job["title"],
            url=job["careers_url"],
            location=locations or job.get("location") or _address(job),
            description=_join(job["description"], job.get("requirements"), sep="\n"),
            apply_url=job.get("careers_apply_url"),
            company=job.get("company_name"),
            external_id=str(job["id"]),
            posted_at=job.get("published_at"),
            employment_type=job.get("employment_type_code"),
        )


def _teamtailor(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    seen: set[str] = set()
    while url:
        if url in seen:
            raise ValueError("Repeated Teamtailor feed page")
        seen.add(url)
        page = _fetch(client, url).json()
        for job in _rows(page, "items"):
            posting = job["_jobposting"]
            places = posting.get("jobLocation") or []
            if isinstance(places, dict):
                places = [places]
            locations = [_address(place.get("address") or {}) for place in places]
            yield Vacancy(
                title=job["title"],
                url=job["url"],
                location=_join(*locations),
                description=job.get("content_html") or posting["description"],
                company=(posting.get("hiringOrganization") or {}).get("name"),
                external_id=str(job["id"]),
                posted_at=job.get("date_published"),
                employment_type=posting.get("employmentType"),
            )
        if not page.get("next_url"):
            return
        next_url = urljoin(url, page["next_url"])
        if urlsplit(next_url)[:2] != urlsplit(url)[:2]:
            raise ValueError("Unexpected Teamtailor feed host")
        url = next_url


def _bamboohr(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    data = _fetch(client, url).json()
    jobs = _rows(data, "result")
    if data.get("meta", {}).get("totalCount", len(jobs)) > len(jobs):
        raise ValueError("Incomplete BambooHR job board")
    for item in jobs:
        job_id = str(item["id"])
        detail = urljoin(url, f"{int(job_id)}/detail")
        job = _fetch(client, detail).json()["result"]["jobOpening"]
        if job.get("jobOpeningStatus", "Open") != "Open":
            continue
        yield Vacancy(
            title=job["jobOpeningName"],
            url=job["jobOpeningShareUrl"],
            location=_join(
                _address(job.get("location") or {}), _address(job.get("atsLocation") or {})
            ),
            description=job["description"],
            external_id=job_id,
            posted_at=job.get("datePosted"),
            employment_type=job.get("employmentStatusLabel"),
        )


def _smartrecruiters(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    # A posting belongs to one country. Ask the API for all Swiss postings, then
    # use the offset it returns to check each page before fetching full ads.
    board = httpx.URL(url).copy_set_param("country", "ch")
    offset = 0
    job_ids: dict[str, None] = {}
    while True:
        page = _fetch(client, board.copy_set_param("offset", offset)).json()
        rows = _rows(page, "content")
        if page["offset"] != offset or (not rows and offset < page["totalFound"]):
            raise ValueError("SmartRecruiters returned an incomplete page")
        for row in rows:
            job_ids[str(int(row["id"]))] = None
        offset += len(rows)
        if offset >= page["totalFound"]:
            break

    def detail(job_id: str) -> Vacancy | None:
        endpoint = f"{url.partition('?')[0]}/{job_id}"
        job = _fetch(client, endpoint).json()
        if not job.get("active", True):
            return None
        sections = job["jobAd"]["sections"].values()
        body = [_join(s.get("title"), s["text"], sep="\n") for s in sections if s and s.get("text")]
        return Vacancy(
            title=job["name"],
            url=job["postingUrl"],
            location=_address(job["location"]),
            description="\n".join(body),
            apply_url=job.get("applyUrl"),
            company=(job.get("company") or {}).get("name"),
            external_id=job_id,
            posted_at=job.get("releasedDate"),
            employment_type=(job.get("typeOfEmployment") or {}).get("label"),
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        for job in pool.map(detail, job_ids):
            if job:
                yield job


def _personio_detail(client: httpx.Client, url: str, job_id: str) -> Vacancy:
    job_url = urljoin(url, f"/job/{job_id}")
    page = document(_fetch(client, job_url))
    title = page.find_class("job-position-title")
    info = page.find_class("jb-attribute")
    body = page.find_class("detail-content-block")
    if not title or not body:
        raise ValueError(f"Missing Personio vacancy {job_id}")
    links = page.xpath('//a[contains(@class, "action-form-toggle")]/@href')
    return Vacancy(
        title=title[0].text_content().strip(),
        url=job_url,
        location=info[0][0].text_content().strip() if info and len(info[0]) else "",
        description="\n".join(html.tostring(p, encoding="unicode") for p in body),
        apply_url=urljoin(job_url, links[0]) if links else None,
        external_id=job_id,
    )


def _personio_html(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    page = document(_fetch(client, url))
    ids = dict.fromkeys(
        match[1]
        for link in page.xpath("//a/@href")
        if (match := re.fullmatch(r"/job/(\d+)/?", urlsplit(link).path))
    )
    if not ids and not page.find_class("no-jobs-title"):
        raise ValueError("Unrecognized Personio career page")
    for job_id in ids:
        yield _personio_detail(client, url, job_id)


def _personio(client: httpx.Client, url: str) -> Iterator[Vacancy]:
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(_fetch(client, url).content, parser)
    if root.tag != "workzag-jobs":
        raise ValueError("Unrecognized Personio XML")
    for job in root.findall("position"):
        job_id = str(int(job.findtext("id")))
        description = (job.findtext("jobDescriptionCombined") or "").strip()
        if not description:
            description = "\n".join(
                _join(section.findtext("name"), section.findtext("value"), sep="\n")
                for section in job.findall("jobDescriptions/jobDescription")
                if section.findtext("value")
            )
        offices = [office.text for office in job.findall("additionalOffices/office")]
        location = _join(job.findtext("office"), *offices)
        if not description:
            # The requested language can be missing for individual positions.
            if _OPEN_APPLICATION.search(job.findtext("name") or ""):
                continue
            if location and not swiss_location(location):
                continue
            yield _personio_detail(client, url, job_id)
            continue
        yield Vacancy(
            title=job.findtext("name"),
            url=urljoin(url, f"/job/{job_id}"),
            location=location,
            description=description,
            apply_url=job.findtext("applyUrl"),
            external_id=job_id,
            posted_at=job.findtext("createdAt"),
            employment_type=job.findtext("schedule") or job.findtext("employmentType"),
        )


_READERS = {
    "ashby": _ashby,
    "bamboohr": _bamboohr,
    "greenhouse": _greenhouse,
    "lever": _lever,
    "personio": _personio,
    "personio_html": _personio_html,
    "recruitee": _recruitee,
    "smartrecruiters": _smartrecruiters,
    "teamtailor": _teamtailor,
    "workable": _workable,
}


def collect(source: Source, client: httpx.Client) -> list[Vacancy]:
    reader = _READERS[source.options["provider"]]
    try:
        return list(reader(client, source.options.get("feed_url", source.url)))
    except httpx.HTTPStatusError as exc:
        # Smallpdf still embeds a removed Ashby board. Prefer it again if
        # restored. Do not hide rate limits, server outages or schema changes.
        alternate = source.options.get("workable_if_missing")
        if exc.response.status_code != 404 or not alternate or reader is not _ashby:
            raise
        return list(_workable(client, alternate))
