"""Public SAP SuccessFactors catalogs and employer-hosted job details."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from html import unescape
from urllib.parse import urljoin, urlsplit

import httpx
from scrapling import Selector

from ..companies import suva
from .common import Source, Vacancy, clean_text, swiss_location


def zurich(source: Source, client: httpx.Client) -> list[Vacancy]:
    # SAP's copy contains just the title. The city's public job portal
    # publishes full job descriptions and links back to SAP for applying.
    response = client.get(source.options["board"]).raise_for_status()
    doc = Selector(response.text)
    search = doc.css("stzh-search[api]")[0]
    api = urljoin(str(response.url), search.attrib["api"])
    params = {
        field.attrib["name"]: field.attrib["value"]
        for field in search.css("input[type=hidden][name][value]")
    }
    params.update(variant=search.attrib["variant"], limit=100)
    records = {}
    while True:
        params["offset"] = len(records)
        data = client.get(api, params=params).raise_for_status().json()
        total = data["meta"]["total"]
        for row in data["results"]:
            link = urljoin(api, row["href"].split("?")[0])
            records[link] = row["heading"]
        if (
            data.get("error")
            or len(records) > total
            or len(records) != params["offset"] + len(data["results"])
        ):
            raise ValueError("Inconsistent Stadt Zürich results")
        if len(records) == total:
            break
        if not data["results"]:
            raise ValueError("Incomplete Stadt Zürich search")

    def detail(link):
        page = Selector(client.get(link).raise_for_status().text)
        content = page.css("stzh-pagecontent stzh-heading, stzh-pagecontent stzh-richtext")
        apply = page.css('stzh-cta[label="Bewerben"]::attr(href)').get()
        return Vacancy(
            title=records[link],
            url=link,
            location="Zürich, CH",
            description="\n".join(clean_text(node.get()) for node in content),
            external_id=link.rsplit("/", 1)[-1].removesuffix(".html"),
            apply_url=apply,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(detail, records))


def _classic(client: httpx.Client, board: httpx.URL) -> list[Vacancy]:
    """Both table and responsive tile lists accept startrow offsets."""
    records = {}
    for attempt in range(3):
        offset = 0
        while True:
            url = board.copy_set_param("startrow", offset)
            result = client.get(url).raise_for_status()
            doc = Selector(result.text)
            if doc.css("#noresults") and not offset:
                # The table below this message contains unrelated recommendations.
                return []
            tiles = re.search(r'jobRecordsFound:\s*parseInt\("(\d+)"\)', result.text)
            if tiles:
                total = int(tiles.group(1))
            else:
                label = doc.css(".paginationLabel b::text").getall()
                if not label:
                    raise ValueError("Missing SuccessFactors search results")
                total = int(re.sub(r"\D", "", label[-1]))
            rows = doc.css("tr.data-row, li.job-tile")
            for row in rows:
                title = row.css("a.jobTitle-link")[0]
                link = result.url.join(title.attrib["href"])
                key = link.path.rstrip("/").split("/")[-1]
                if link.host != board.host or not key.isdigit():
                    raise ValueError("Unexpected SuccessFactors detail URL")
                location = row.css('.jobLocation, [id$="desktop-section-customfield5-value"]')
                records[key] = Vacancy(
                    title=title.get_all_text(strip=True),
                    url=str(link),
                    external_id=key,
                    location=location[0].get_all_text(strip=True) if location else "",
                    description="",
                )
            offset += len(rows)
            if offset >= total:
                break
            if not rows:
                raise ValueError("Empty SuccessFactors page before last result")
        if len(records) == total:
            return list(records.values())
    raise ValueError(f"SuccessFactors returned {len(records)} unique jobs of {total}")


def _unified(client: httpx.Client, board: httpx.URL, locale: str, field: str) -> list[Vacancy]:
    """A unified search operates in one locale, including its country names."""
    response = client.get(board.copy_set_param("locale", locale)).raise_for_status()
    token = suva.CSRF_TOKEN_PATTERN.search(response.text)
    if not token:
        raise ValueError("Missing SuccessFactors search form")
    category = re.search(r'categoryId:\s*"(\d+)"', response.text)
    brand = re.search(r'\bbrand:\s*"([^"]+)"', response.text)
    country = {"de": "Schweiz", "fr": "Suisse", "it": "Svizzera"}.get(
        locale.split("_")[0], "Switzerland"
    )
    params = {
        "locale": locale,
        "sortBy": "recent",
        "keywords": "",
        "skills": [],
        "brand": brand.group(1) if brand else "",
        "categoryId": int(category.group(1)) if category else 0,
        "location": country if field == "location" else "",
        "facetFilters": {} if field in {"all", "location"} else {field: [country]},
        "alertId": "",
        "rcmCandidateId": "",
    }
    endpoint = board.join("/services/recruiting/v1/jobs")
    headers = {"X-CSRF-Token": token.group(1), "Accept": "application/json"}
    records = {}
    for order in ("recent", "relevance", "") * 3:
        params["sortBy"] = order
        page_number = offset = 0
        while True:
            params["pageNumber"] = page_number
            raw = client.post(endpoint, headers=headers, json=params).raise_for_status().json()
            total = raw["totalJobs"]
            if total == 0 and not offset and not records:
                return []
            items = raw["jobSearchResult"]
            for item in items:
                record = item["response"]
                key = str(record["id"])
                slug = unescape(record.get("unifiedUrlTitle") or record["urlTitle"])
                languages = record.get("supportedLocales") or []
                suffix = (
                    "-" + (locale if locale in languages else languages[0]) if languages else ""
                )
                prefix = record.get("brandUrl")
                path = f"/{prefix}/" if prefix and prefix != "default" else "/"
                link = board.join(f"{path}job/{slug}/{key}{suffix}/")
                if link.host != board.host or not key.isdigit():
                    raise ValueError("Unexpected SuccessFactors vacancy URL")
                locations = record.get("jobLocationShort") or [record.get("custprimecity")]
                places = [clean_text(place).strip(" ,") for place in locations if place]
                title = unescape(record["unifiedStandardTitle"])
                if prefix == "wincasa":
                    # Some short addresses include only the street. The title
                    # also identifies the office before the workload.
                    match = re.search(r", ([^,]+)(?:, [^,]+)?, \d[^,]*%$", title)
                    if match and not any(match.group(1) in place for place in places):
                        places.append(match.group(1))
                entities = record.get("legalEntity_obj") or []
                records[key] = Vacancy(
                    title=title,
                    url=str(link),
                    external_id=key,
                    company=entities[0] if entities else None,
                    location="; ".join(dict.fromkeys(places)) or "Switzerland",
                    description="",
                )
            if len(records) == total:
                return list(records.values())
            offset += len(items)
            if offset >= total:
                break
            if not items:
                raise ValueError("Empty SuccessFactors page before last result")
            page_number += 1
        # Reconcile ties in posting date across page boundaries.
        if len(records) == total:
            return list(records.values())
    raise ValueError(f"SuccessFactors returned {len(records)} unique jobs of {total}")


def _bechtle(records: list[Vacancy]) -> list[Vacancy]:
    """The CandidateUI component renders the description in a shadow DOM."""
    from scrapling.fetchers import DynamicSession

    jobs = []
    with DynamicSession(
        headless=True,
        google_search=False,
        capture_xhr=r"^https://production\.api\.recruiting-solutions\.org/search$",
    ) as browser:
        for vacancy in records:
            page = browser.fetch(vacancy.url, network_idle=True)
            if page.status != 200:
                raise ValueError(f"Bechtle vacancy page returned {page.status}")
            rows = (
                row
                for result in page.captured_xhr
                if result.status == 200
                for row in result.json().get("value", [])
                if str(row.get("jobId", "")).split("-")[0] == vacancy.external_id
                and row.get("description")
            )
            item = next(rows, None)
            if item is None:
                raise ValueError(f"Missing Bechtle details for {vacancy.external_id}")
            jobs.append(replace(vacancy, description=item["description"]))
    return jobs


def successfactors(source: Source, client: httpx.Client) -> list[Vacancy]:
    board = httpx.URL(source.options.get("board", source.url))
    if board.path == "/":
        board = board.join("/search/")
    if locales := source.options.get("locales"):
        records = {}
        for locale in locales:
            field = source.options.get("filter", "jobLocationCountry")
            for job in _unified(client, board, locale, field):
                if urlsplit(job.url).path.split("/")[1] not in source.options.get(
                    "exclude_brands", []
                ):
                    records.setdefault(job.external_id, job)
        vacancies = list(records.values())
    else:
        if source.options.get("country") == "CH":
            board = board.copy_set_param("locationsearch", "Switzerland")
        vacancies = _classic(client, board)
    if board.host == "jobs.bechtle.com" and vacancies:
        return _bechtle(vacancies)
    if board.host == "jobs.brueckner-group.com" and board.path.startswith("/packsysglobal/"):
        # All languages share a single international category. The permanent
        # "General Application" form is present even with no actual jobs.
        vacancies = [
            job
            for job in vacancies
            if job.title.casefold() != "general application" and swiss_location(job.location)
        ]

    def detail(job: Vacancy) -> Vacancy:
        result = client.get(job.url).raise_for_status()
        page = Selector(result.text)
        parts = page.css('[itemprop="description"], #unifyJobFooter .joblayouttoken')
        if not parts:
            parts = [
                el
                for el in page.css(".jobDisplay .joblayouttoken")
                if len(el.get_all_text(strip=True)) > 100
            ]
        description = "\n".join(dict.fromkeys(clean_text(el.get()) for el in parts))
        if not description or description.strip() == job.title:
            raise ValueError(f"Missing SuccessFactors job description at {job.url}")
        path = page.css("a.dialogApplyBtn::attr(href)").get()
        locality = page.css("[itemprop=addressLocality]::attr(content)").get()
        return replace(
            job,
            url=str(result.url),
            description=description,
            location=job.location or locality or "Switzerland",
            apply_url=urljoin(str(result.url), path) if path else None,
        )

    with ThreadPoolExecutor(max_workers=source.options.get("detail_workers", 4)) as pool:
        return list(pool.map(detail, vacancies))
