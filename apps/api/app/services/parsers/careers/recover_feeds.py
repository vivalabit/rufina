"""Employer-hosted boards with browser widgets or custom search filters."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

from lxml import etree, html

from app.services.parsers.scrapling_client import ScraplingClient

from .common import Source, Vacancy, swiss_location
from .pages import _apply, _page, _schema


def _widget(
    client: ScraplingClient,
    url: str,
    host: str,
    path: str,
    key: str,
    *,
    reject_cookies: bool = False,
) -> dict[str, Any]:
    """Read only the public results loaded by the site's own job widget."""
    results = []

    def receive(response):
        target = urlsplit(response.url)
        if target.hostname != host or target.path != path or response.status != 200:
            return
        payload = response.json()
        value = payload
        for field in key.split("."):
            if not isinstance(value, dict) or field not in value:
                return
            value = value[field]
        results.append(payload)

    def setup(page):
        page.on("response", receive)

    def render(page):
        if reject_cookies:
            page.get_by_text("Deny all", exact=True).first.click(timeout=8000)
        for _ in range(120):
            if results:
                break
            page.wait_for_timeout(100)

    client.dynamic(url, page_setup=setup, page_action=render).raise_for_status()
    if not results:
        raise ValueError(f"Job widget at {host} did not return {key}")
    return results[-1]


def _description(page: html.HtmlElement, selector: str) -> str:
    parts = [html.tostring(n, encoding="unicode") for n in page.cssselect(selector)]
    if not parts:
        raise ValueError(f"Missing job description at {selector}")
    return "\n".join(parts)


def _hibob(source: Source, client: ScraplingClient) -> list[Vacancy]:
    board = source.options["board"]
    jobs = _widget(client, board, urlsplit(board).hostname, "/api/job-ad", "jobAdDetails")[
        "jobAdDetails"
    ]
    vacancies = []
    for job in jobs:
        locations = job.get("postingLocations") or [
            {"name": job.get("site"), "country": job.get("country")}
        ]
        places = []
        for place in locations:
            name = place.get("displayValue") or place.get("name") or place.get("city") or ""
            country = place.get("country") or ""
            if country == "Switzerland" or (not country and swiss_location(name)):
                places.append(name if country in name else f"{name}, {country}".strip(", "))
        if not places:
            continue
        labels = job.get("sectionLabels") or {}
        sections = [
            f"<h3>{labels.get(key) or key.title()}</h3>{job[key]}"
            for key in ("description", "responsibilities", "requirements", "benefits")
            if job.get(key)
        ]
        vacancies.append(
            Vacancy(
                job["title"],
                f"{board}/{job['id']}",
                "; ".join(dict.fromkeys(places)),
                "\n".join(sections),
                external_id=job["id"],
                posted_at=job.get("publishedAt"),
                employment_type=job.get("employmentType"),
            )
        )
    return vacancies


def _breezy(source: Source, client: ScraplingClient) -> list[Vacancy]:
    board = source.options["board"]
    jobs = client.get(board + "/json").raise_for_status().json()
    vacancies = []
    for job in jobs:
        locations = job.get("locations") or [job.get("location") or {}]
        places = [
            ", ".join(filter(None, [place.get("city"), "Switzerland"]))
            for place in locations
            if (place.get("country") or {}).get("id") == "CH"
        ]
        if not places:
            continue
        url = job["url"]
        if not url.startswith(board + "/p/"):
            raise ValueError("Unexpected Breezy job URL")
        page = _page(client.get(url))
        data = _schema(page)
        vacancies.append(
            Vacancy(
                job["name"],
                url,
                "; ".join(dict.fromkeys(places)),
                data.get("description") or _description(page, ".position-description"),
                external_id=job["id"],
                posted_at=job.get("published_date"),
                employment_type=(job.get("type") or {}).get("name"),
            )
        )
    return vacancies


def _ublox(source: Source, client: ScraplingClient) -> list[Vacancy]:
    indexes = _widget(
        client,
        source.url,
        "l87m8knomj-dsn.algolia.net",
        "/1/indexes/*/queries",
        "results",
        reject_cookies=True,
    )
    listing = indexes["results"][0]
    if listing["nbHits"] != len(listing["hits"]):
        raise ValueError("Incomplete u-blox index")
    vacancies = []
    for item in listing["hits"]:
        places = [p for p in item.get("also_available_in") or [] if swiss_location(p)]
        if not places:
            places = [p for p in item["locations_legacy"] if swiss_location(p)]
        if not places:
            continue
        url = item["link_https"]
        if not url.startswith("https://fs-4627.my.salesforce-sites.com/recruit/"):
            raise ValueError("Unexpected u-blox vacancy URL")
        page = _page(client.get(url))
        # The Salesforce schema description only repeats the vacancy title.
        vacancies.append(
            Vacancy(
                item["vacancy_name"],
                url,
                "; ".join(places),
                _description(page, ".pbBody"),
                external_id=item["id"],
                posted_at=_schema(page).get("datePosted"),
                employment_type=item.get("percentage"),
            )
        )
    return vacancies


def _hapa(source: Source, client: ScraplingClient) -> list[Vacancy]:
    listing = _widget(client, source.url, "emea3.recruitmentplatform.com", "/fo/rest/jobs", "jobs")
    if listing["globals"]["jobsCount"] != len(listing["jobs"]):
        raise ValueError("Incomplete TalentLink listing")
    vacancies = []
    for row in listing["jobs"]:
        job = row["jobFields"]
        if job["COUNTRYLABEL"] != "Switzerland":
            continue
        title = job["jobTitle"]
        detail = urljoin(
            source.url,
            "/modules/custom/coesia_talentlink/vendor/fo/details.html"
            f"?jobId={row['id']}&jobTitle={quote(title, safe='')}",
        )
        sections = [
            f"<h3>{field['title']}</h3>{field['content']}"
            for field in row["customFields"]
            if field.get("content")
        ]
        vacancies.append(
            Vacancy(
                title,
                detail,
                f"{job['SLOCATION']}, Switzerland",
                "\n".join(sections),
                apply_url=job["applicationUrl"],
                external_id=job["jobNumber"],
            )
        )
    return vacancies


def _goldman(source: Source, client: ScraplingClient) -> list[Vacancy]:
    vacancies = []
    seen = set()
    page_number = 1
    while True:
        url = f"{source.url}?LOCATION=Zurich&page={page_number}&sort=RELEVANCE"
        payload = _widget(
            client,
            url,
            "api-higher.gs.com",
            "/gateway/api/v1/graphql",
            "data.roleSearch",
        )
        jobs = payload["data"]["roleSearch"]
        for job in jobs["items"]:
            role = job["externalSource"]["sourceId"]
            if role in seen:
                raise ValueError("Repeated Goldman Sachs role")
            seen.add(role)
            cities = [p["city"] for p in job["locations"] if p["country"] == "Switzerland"]
            if not cities:
                raise ValueError("Goldman Sachs search ignored the location")
            link = urljoin(source.url, f"/roles/{role}")
            page = _page(client.get(link))
            vacancies.append(
                Vacancy(
                    job["jobTitle"],
                    link,
                    ", ".join(cities + ["Switzerland"]),
                    _description(page, ".job-description"),
                    apply_url=_apply(page, link),
                    external_id=role,
                )
            )
        if len(seen) == jobs["totalCount"]:
            return vacancies
        if not jobs["items"] or len(seen) > jobs["totalCount"]:
            raise ValueError("Incomplete Goldman Sachs listing")
        page_number += 1


def _rheinmetall(source: Source, client: ScraplingClient) -> list[Vacancy]:
    api = urljoin(source.url, "/api" + urlsplit(source.url).path)

    def search(params):
        data = client.get(api, params=params).raise_for_status().json()
        for block in data["elements"]["areablock"]:
            if "search" in block["data"]:
                return block["data"]["search"]
        raise ValueError("Missing Rheinmetall search component")

    uid = search({})["uid"]
    links = {}
    params = {uid + "term": "", uid + "filter": quote('{"countries":["Switzerland"]}')}
    first = search(params)
    if first.get("mergedFilter", {}).get("countries") != ["Switzerland"]:
        raise ValueError("Rheinmetall search ignored the country")
    total = first["hits"]
    # This board can return different ordering on adjacent pages. Read a
    # bounded number of passes, checking unique links against its total.
    for attempt in range(4):
        for number in range(1, first["pages"] + 1):
            if number == 1 and attempt == 0:
                listing = first
            else:
                listing = search({**params, uid + "page": number})
            if listing["hits"] != total:
                raise ValueError("Rheinmetall listing changed during pagination")
            for job in listing["results"]:
                if not job["url"].startswith("/de/job/"):
                    raise ValueError("Unexpected Rheinmetall detail link")
                links[urljoin(source.url, job["url"])] = None
            if len(links) == total:
                break
        if len(links) == total:
            break
    if len(links) != total:
        raise ValueError(f"Incomplete Rheinmetall listing ({len(links)} of {total})")

    def detail(url):
        page = _page(client.get(url))
        job = _schema(page)
        address = job["jobLocation"]["address"]
        towns = address["addressLocality"]
        if isinstance(towns, str):
            towns = [towns]
        if "Switzerland" not in address["addressCountry"]:
            raise ValueError("Rheinmetall search ignored the country")
        return Vacancy(
            job["title"],
            url,
            ", ".join([*towns, "Switzerland"]),
            _description(page, "main .wysiwyg"),
            apply_url=_apply(page, url),
            company=job["hiringOrganization"]["name"],
            posted_at=job.get("datePosted"),
            external_id=url.rsplit("/", 1)[-1],
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(detail, links))


def _meta(source: Source, client: ScraplingClient) -> list[Vacancy]:
    board = source.options["board"]
    response = client.dynamic(board, wait_selector='a[href*="/profile/job_details/"]')
    page = _page(response)
    paths = dict.fromkeys(page.xpath('//a[starts-with(@href, "/profile/job_details/")]/@href'))
    count = re.search(r"(\d+)\s+Items?\b", " ".join(page.itertext()))
    if not count or len(paths) != int(count.group(1)):
        raise ValueError("Incomplete Meta regional search")
    vacancies = []
    for path in paths:
        url = urljoin(board, path)
        details = _schema(_page(client.get(url)))
        places = [
            place["name"]
            for place in details["jobLocation"]
            if place["address"].get("addressCountry") == "CH"
        ]
        if not places:
            raise ValueError("Meta search ignored the location")
        description = [details["description"]]
        for key in ("responsibilities", "qualifications"):
            if details.get(key):
                description.extend([key.title(), details[key]])
        vacancies.append(
            Vacancy(
                details["title"],
                url,
                "; ".join(places),
                "\n".join(description),
                external_id=path.rsplit("/", 1)[-1],
                posted_at=details.get("datePosted"),
                employment_type=details.get("employmentType"),
            )
        )
    return vacancies


def _kyndryl(source: Source, client: ScraplingClient) -> list[Vacancy]:
    board = source.options["board"]
    vacancies = []
    seen = set()
    for location in ("Switzerland", "Zurich"):
        feed = client.get(f"{board}/{location}/feed/").raise_for_status()
        xml = etree.fromstring(feed.content, parser=etree.XMLParser(resolve_entities=False))
        if xml.tag != "rss" or xml.find("channel") is None:
            raise ValueError("Expected Kyndryl RSS feed")
        for item in xml.findall("channel/item"):
            url = item.findtext("link") or ""
            if not url.startswith("https://kyndryl.avature.net/careersmarketplace/JobDetail/"):
                raise ValueError("Unexpected Kyndryl vacancy link")
            if url in seen:
                continue
            seen.add(url)
            page = _page(client.get(url))
            fields = {
                label.text_content().strip(): label.getnext().text_content().strip()
                for label in page.cssselect(
                    ".generalinformation .article__content__view__field__label"
                )
            }
            if not swiss_location(fields["Location"]):
                continue
            vacancies.append(
                Vacancy(
                    item.findtext("title"),
                    url,
                    fields["Location"],
                    _description(page, "article.description"),
                    apply_url=_apply(page, url),
                    external_id=fields.get("Job ref"),
                    employment_type=fields.get("Time type"),
                )
            )
    return vacancies


def collect(source: Source, client: ScraplingClient) -> list[Vacancy]:
    adapter = {
        "hibob": _hibob,
        "breezy": _breezy,
        "ublox": _ublox,
        "hapa": _hapa,
        "goldman": _goldman,
        "rheinmetall": _rheinmetall,
        "meta": _meta,
        "kyndryl": _kyndryl,
    }[source.options["platform"]]
    return adapter(source, client)
