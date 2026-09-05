"""Swiss searches on employer-operated enterprise recruiting systems."""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from scrapling import Selector

from ..companies import galaxus, sunrise
from ..companies import oracle_switzerland as oracle
from ..companies import ubs_students_graduates as ubs
from ..companies.unisys_switzerland import SWITZERLAND_COUNTRY_FACET, iter_facet_nodes
from .common import Source, Vacancy, clean_text, swiss_location
from .enterprise_sap import successfactors, zurich


def _workday(source: Source, client: httpx.Client) -> list[Vacancy]:
    board = source.options.get("board", source.url).split("?")[0].rstrip("/")
    url = urlsplit(board)
    tenant = url.path.split("/")[-2] if "/recruiting/" in url.path else url.hostname.split(".")[0]
    api = urljoin(board, f"/wday/cxs/{tenant}/{url.path.split('/')[-1]}")
    interval = source.options.get("request_interval", 0)
    next_request = 0.0

    def request(path, payload=None):
        nonlocal next_request
        for attempt in range(3):
            # Busy tenants rate-limit both search and detail requests. Space
            # out all requests on these boards, including pagination.
            if interval and (pause := next_request - time.monotonic()) > 0:
                time.sleep(pause)
            response = (
                client.get(api + path) if payload is None else client.post(api + path, json=payload)
            )
            if interval:
                next_request = time.monotonic() + interval
            if attempt < 2 and response.status_code == 429:
                delay = response.headers.get("Retry-After", str(2 ** (attempt + 1)))
                if delay.isdigit() and int(delay) <= 10:
                    time.sleep(int(delay))
                    continue
            return response.raise_for_status().json()

    def page(offset, filters):
        return request(
            "/jobs",
            {
                "appliedFacets": filters,
                "limit": 20,
                "offset": offset,
                "searchText": source.options.get("query", ""),
            },
        )

    # Country facets can be custom fields (Salesforce), nested under
    # locationMainGroup, or absent on a site with just one Swiss office.
    field = source.options.get("country_facet")
    country_value = source.options.get("country_value", SWITZERLAND_COUNTRY_FACET)
    filters = {field: [country_value]} if field else {}
    first = page(0, filters)
    if first["total"] == 0:
        return []
    if not filters:
        facets = list(iter_facet_nodes(first["facets"]))
        for facet in facets:
            if any(v.get("id") == SWITZERLAND_COUNTRY_FACET for v in facet["values"]):
                filters[facet["facetParameter"]] = [SWITZERLAND_COUNTRY_FACET]
                break
        if not filters and any(f["facetParameter"] == "locationCountry" for f in facets):
            return []
        if not filters:
            for facet in facets:
                if facet["facetParameter"] in {"locations", "primaryLocation"}:
                    locations = [
                        v["id"] for v in facet["values"] if swiss_location(v.get("descriptor", ""))
                    ]
                    if locations:
                        filters[facet["facetParameter"]] = locations
                        break
        if filters:
            first = page(0, filters)

    total = first["total"]
    if field:
        counts = [
            choice["count"]
            for facet in iter_facet_nodes(first["facets"])
            if facet["facetParameter"] == field
            for choice in facet["values"]
            if choice.get("id") == country_value
            and (
                country_value == SWITZERLAND_COUNTRY_FACET
                or choice.get("descriptor") == "Switzerland"
            )
        ]
        if counts != [total]:
            raise ValueError("Workday returned an unverified Swiss country filter")
    records = {}
    current = first
    while True:
        entries = current["jobPostings"]
        for item in entries:
            path = item["externalPath"]
            if not re.fullmatch(r"/job/[^?#]+", path) or ".." in path.split("/") or path in records:
                raise ValueError("Workday returned an invalid or repeated vacancy path")
            records[path] = item
        if len(records) == total:
            break
        if not entries or len(records) > total:
            raise ValueError("Incomplete Workday catalog")
        current = page(len(records), filters)

    def detail(path):
        listed_location = records[path].get("locationsText") or ""
        # When no country filter exists, multi-location labels require
        # individual inspection even when the primary office is abroad.
        if (
            not filters
            and listed_location
            and not (
                swiss_location(listed_location)
                or re.search(r"\d+ (?:locations|Standorte)", listed_location, re.IGNORECASE)
            )
        ):
            return None
        try:
            info = request(path)["jobPostingInfo"]
        except httpx.HTTPError as exc:
            if not filters:
                raise
            item = records[path]
            return Vacancy(
                title=item["title"],
                url=board + path,
                location=item.get("locationsText") or "Switzerland",
                description="",
                detail_error=str(exc),
                external_id=path,
            )
        locations = [info.get("location"), *(info.get("additionalLocations") or [])]
        location = "; ".join(dict.fromkeys(loc for loc in locations if loc))
        country = info.get("country") or {}
        if (
            not filters
            and country.get("id") != SWITZERLAND_COUNTRY_FACET
            and not swiss_location(location)
        ):
            return None
        public = info.get("externalUrl") or board + path
        return Vacancy(
            title=info.get("title") or records[path]["title"],
            url=public,
            location=location or "Switzerland",
            description=info["jobDescription"],
            external_id=info.get("jobReqId") or path,
            posted_at=info.get("startDate"),
            employment_type=info.get("timeType"),
        )

    with ThreadPoolExecutor(max_workers=1 if interval else 2) as pool:
        jobs = [job for job in pool.map(detail, records) if job is not None]
    if jobs and all(job.detail_error for job in jobs):
        raise ValueError(f"No Workday details available: {jobs[0].detail_error}")
    return jobs


def _oracle(source: Source, client: httpx.Client) -> list[Vacancy]:
    url = source.options.get("board", source.url)
    board = url.split("?")[0].rstrip("/").removesuffix("/jobs")
    api = urljoin(board, "/hcmRestApi/resources/latest/recruitingCEJobRequisition")
    site = board.split("/")[-1]
    country_id = parse_qs(urlsplit(url).query).get("locationId", [None])[0]
    country = (
        f"locationId={country_id},selectedLocationsFacet={country_id}"
        if country_id
        else "location=Switzerland"
    )
    records = {}
    while True:
        offset = len(records)
        params = {
            "onlyData": "true",
            "expand": (
                "requisitionList.workLocation,requisitionList.otherWorkLocations,"
                "requisitionList.secondaryLocations"
            ),
            "finder": f"findReqs;siteNumber={site},limit=25,offset={offset},{country}",
        }
        result = client.get(api + "s", params=params, headers=oracle.ORACLE_HEADERS)
        start, total, items = oracle.parse_listing_payload(result.raise_for_status().json())
        records.update((str(item["Id"]), item) for item in items)
        if start != offset or len(records) != offset + len(items) or len(records) > total:
            raise ValueError("Inconsistent Oracle Recruiting page")
        if len(records) == total:
            break
        if not items:
            raise ValueError("Incomplete Oracle Recruiting catalog")

    def detail(key):
        params = {
            "expand": "all",
            "onlyData": "true",
            "finder": f'ById;Id="{key}",siteNumber={site}',
        }
        response = client.get(api + "Details", params=params, headers=oracle.ORACLE_HEADERS)
        data = oracle.parse_detail_payload(response.raise_for_status().json(), expected_job_id=key)
        description = "\n\n".join(
            clean_text(data.get(k))
            for k in (
                "ExternalDescriptionStr",
                "ExternalResponsibilitiesStr",
                "ExternalQualificationsStr",
                "CorporateDescriptionStr",
            )
            if data.get(k)
        )
        return Vacancy(
            title=data["Title"],
            url=f"{board}/job/{key}",
            external_id=key,
            location=oracle.extract_location(records[key]) or "Switzerland",
            description=description or data.get("ShortDescriptionStr", ""),
            posted_at=data.get("ExternalPostedStartDate"),
            employment_type=data.get("JobSchedule"),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(detail, records))


def _ubs(source: Source, client: httpx.Client) -> list[Vacancy]:
    # The professionals' landing page has no preLoadJSON and no saved link
    # search. Its searchResults model contains the current search parameters.
    response = client.get(source.url).raise_for_status()
    fields = json.loads(Selector(response.text).css("#searchResults::attr(value)").get())
    params = response.request.url.params
    metadata = {
        "partner_id": int(params["partnerid"]),
        "site_id": int(params["siteid"]),
        "link_id": "",
        "sort_type": "LastUpdated",
        "encrypted_session": fields["EncryptedSession"],
        "keyword_fields": fields["KeywordCustomSolrFields"],
        "location_fields": fields["LocationCustomSolrFields"],
    }
    records = []
    page = 1
    while True:
        payload = ubs.build_page_payload(metadata, page_number=page)
        payload["location"] = "Switzerland"
        result = client.post(ubs.UBS_SEARCH_API_URL, json=payload, headers={"Referer": source.url})
        items, total = ubs.parse_search_response(result.raise_for_status().json())
        records.extend(items)
        if total is None or (len(records) < total and not items):
            raise ValueError("Incomplete UBS search")
        if len(records) >= total:
            break
        page += 1
    ubs.validate_complete_catalog(records, total_count=total)

    def detail(item):
        key = ubs.extract_job_id(item)
        result = client.get(item["Link"], headers={"Referer": source.url}).raise_for_status()
        data = ubs.parse_detail_html(result.text, expected_job_id=key)
        return Vacancy(
            title=data["title"],
            url=item["Link"],
            company="UBS",
            external_id=key,
            location=", ".join(filter(None, (data["city"], data["location"]))),
            description=data["description"],
            posted_at=data["posted_at"],
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(detail, records))


def _migros(source: Source, client: httpx.Client) -> list[Vacancy]:
    # Multilingual and subsidiary postings have different slugs on the
    # employer's own board. Follow its pagination and deduplicate by UUID.
    links = {}
    page = last = 1
    while page <= last:
        url = httpx.URL(source.url)
        if page > 1:
            url = url.copy_set_param("page", page)
        result = client.get(url).raise_for_status()
        doc = Selector(result.text)
        before = len(links)
        for path in doc.css('li.search-layout-list-item a[href*="/job/"]::attr(href)').getall():
            link = result.url.join(path)
            if link.host != result.url.host:
                raise ValueError("Unexpected Migros vacancy host")
            links[link.path.rstrip("/").split("/")[-1]] = str(link)
        if before == len(links):
            if page == 1 and re.search(r"\b0 (?:Stellen|Jobs)\b", doc.get_all_text(strip=True)):
                return []
            raise ValueError("Missing or repeated Migros results")
        for path in doc.css('a[href*="page="]::attr(href)').getall():
            link = result.url.join(path)
            if link.path == result.url.path and link.params.get("page", "").isdigit():
                last = max(last, int(link.params["page"]))
        page += 1

    def detail(key):
        result = client.get(links[key]).raise_for_status()
        data = galaxus.parse_detail_html(result.text)
        schema = data["schema"]
        locations = schema["jobLocation"]
        if isinstance(locations, dict):
            locations = [locations]
        if not any(loc["address"].get("addressCountry", "CH") == "CH" for loc in locations):
            return None
        return Vacancy(
            title=schema["title"],
            url=str(result.url),
            company=galaxus.extract_company(schema),
            location=galaxus.extract_schema_location(schema) or "Switzerland",
            description=data["description"],
            external_id=key,
            apply_url=data.get("apply_url"),
            posted_at=schema.get("datePosted"),
            employment_type=galaxus.extract_employment_type(schema, {}),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [job for job in pool.map(detail, links) if job is not None]


def _phenom(source: Source, client: httpx.Client) -> list[Vacancy]:
    """Cisco and HPE publish complete listings on their own Phenom sites."""
    board = client.get(source.url).raise_for_status().text
    app = re.search(r"var phApp\s*=\s*phApp\s*\|\|\s*", board)
    if not app:
        raise ValueError("Missing Phenom search configuration")
    config = json.JSONDecoder().raw_decode(board[app.end() :])[0]
    params = {
        "sortBy": "",
        "from": 0,
        "jobs": True,
        "counts": True,
        "pageName": "search-results",
        "size": 50,
        "siteType": "external",
        "keywords": "",
        "selected_fields": {"country": ["Switzerland"]},
        "lang": config["locale"],
        "deviceType": "desktop",
        "country": config["country"],
        "refNum": config["refNum"],
        "ddoKey": "refineSearch",
    }
    records = {}
    while True:
        result = client.post(urljoin(source.url, "/widgets"), json=params).raise_for_status()
        data = result.json()["refineSearch"]
        if data["status"] != 200:
            raise ValueError("Phenom country search failed")
        for row in data["data"].get("jobs", []):
            records[row["jobSeqNo"]] = row
        if len(records) != params["from"] + data["hits"]:
            raise ValueError("Inconsistent Phenom result page")
        if len(records) == data["totalHits"]:
            break
        if not data["hits"] or len(records) > data["totalHits"]:
            raise ValueError("Incomplete Phenom catalog")
        params["from"] = len(records)

    parser = sunrise.SunriseJobsParser(base_url=source.url)

    def detail(row):
        url = parser.build_job_url(row)
        job = sunrise.parse_detail_html(client.get(url).raise_for_status().text)
        if job["jobSeqNo"] != row["jobSeqNo"]:
            raise ValueError("Phenom returned the wrong job")
        places = [p for p in row.get("multi_location", []) if swiss_location(p)]
        if row.get("country") == "Switzerland" and not places:
            places = [row["location"]]
        return Vacancy(
            title=job["title"],
            url=job.get("canonical_url") or url,
            apply_url=job.get("applyUrl"),
            location="; ".join(places) or "Switzerland",
            description=job["description"],
            external_id=row["jobSeqNo"],
            posted_at=job.get("postedDate"),
            employment_type=job.get("type"),
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(detail, records.values()))


def _dxc(source: Source, client: httpx.Client) -> list[Vacancy]:
    """An employer search rendered by the CWS widget, with JSON-LD details."""
    from scrapling.fetchers import DynamicSession

    board = httpx.URL(source.url).join("/job-search-results/")
    links = {}

    def ready(page):
        page.wait_for_function(
            r"""() => /^\d+$/.test(document.querySelector('#live-results-counter')?.textContent)
                && (document.querySelector('#widget-jobsearch-results-list .jobTitle a')
                    || document.querySelector('#live-results-aria')?.textContent.startsWith('0 Live Results'))"""
        )

    with DynamicSession(headless=True, google_search=False) as browser:
        page_number = 1
        while True:
            url = board.copy_merge_params({"compliment": "Switzerland", "pg": page_number})
            page = browser.fetch(str(url), page_action=ready)
            if page.status != 200:
                raise ValueError(f"DXC search returned {page.status}")
            total = int(page.css("#live-results-counter::text").get() or "-1")
            before = len(links)
            for href in page.css("#widget-jobsearch-results-list .jobTitle a::attr(href)").getall():
                target = board.join(href)
                if target.host != board.host or not target.path.startswith("/job/"):
                    raise ValueError("Unexpected DXC job link")
                links[str(target)] = None
            if total == 0 and not any(
                text.startswith("0 Live Results")
                for text in page.css("#live-results-aria::text").getall()
            ):
                raise ValueError("Unconfirmed empty DXC catalog")
            if len(links) == total:
                break
            if len(links) > total or len(links) == before:
                raise ValueError("Incomplete DXC search results")
            page_number += 1

    jobs = []
    for link in links:
        doc = Selector(client.get(link).raise_for_status().text)
        schema = galaxus.extract_job_posting_schema(doc)
        jobs.append(
            Vacancy(
                title=schema["title"],
                url=link,
                location=schema["jobLocation"]["address"]["addressLocality"] + ", CH",
                description=schema["description"],
                posted_at=schema.get("datePosted"),
                external_id=urlsplit(link).path.split("/")[2],
            )
        )
    return jobs


def _tata(source: Source, client: httpx.Client) -> list[Vacancy]:
    api = "https://io.spire2grow.com/ies/v1/p/"
    host = urlsplit(source.url).hostname
    workspace = client.get(api + "workspaceId", params={"domain": host}).raise_for_status().text
    params = {"page": 1, "size": 100, "selectedSortField": "postedOn", "selectedSortOrder": "desc"}
    seen = set()
    jobs = []
    while True:
        response = (
            client.get(
                api + "requisition/_search", headers={"workspaceid": workspace}, params=params
            )
            .raise_for_status()
            .json()
        )
        for item in response["entities"]:
            key = str(item["displayId"])
            if key in seen or item["workspaceId"] != workspace:
                raise ValueError("Inconsistent Tata Communications search page")
            seen.add(key)
            locations = [
                location["fqLocationName"]
                for location in item.get("jobLocation") or []
                if location.get("countryCode") in {"CH", "CHE"}
            ]
            if locations:
                jobs.append(
                    Vacancy(
                        title=item["jobTitle"],
                        url=urljoin(source.url, f"/jobs/{key}"),
                        description=item["jobDescription"],
                        location="; ".join(locations),
                        external_id=key,
                        employment_type=item.get("employmentType"),
                    )
                )
        if len(seen) == response["total"]:
            return jobs
        if not response["entities"] or len(seen) > response["total"]:
            raise ValueError("Incomplete Tata Communications catalog")
        params["page"] += 1


def collect(source: Source, client: httpx.Client) -> list[Vacancy]:
    reader = {
        "workday": _workday,
        "tata": _tata,
        "dxc": _dxc,
        "phenom": _phenom,
        "oracle": _oracle,
        "ubs": _ubs,
        "migros": _migros,
        "successfactors": successfactors,
        "zurich": zurich,
    }[source.options["platform"]]
    jobs = reader(source, client)
    if any(
        not (
            job.title
            and job.url
            and job.location
            and (clean_text(job.description) or job.detail_error)
        )
        for job in jobs
    ):
        raise ValueError(f"{source.name} returned incomplete vacancy details")
    return jobs
