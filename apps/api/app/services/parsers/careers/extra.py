"""Employer boards with Swiss search forms, structured data or job sitemaps."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree, html

from .common import Source, Vacancy, clean_text, swiss_location
from .feeds import _address, _fetch, _join, _rows


def _parallel(items, detail) -> list[Vacancy]:
    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(detail, items))


def _posting(page: html.HtmlElement) -> dict:
    for script in page.xpath('//script[@type="application/ld+json"]/text()'):
        if "JobPosting" not in script:
            continue
        data = json.loads(script, strict=False)
        nodes = data if isinstance(data, list) else data.get("@graph", [data])
        for node in nodes:
            if node.get("@type") == "JobPosting":
                return node
    raise ValueError("Expected a JobPosting on the vacancy page")


def _structured(job: dict, url: str) -> Vacancy:
    places = job.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    contract = job.get("employmentType")
    body = job["description"]
    for field in ("responsibilities", "skills", "additionalInformation"):
        section = job.get(field)
        if section and clean_text(section) not in clean_text(body):
            body += "\n" + section
    return Vacancy(
        title=job["title"],
        url=url,
        location=_join(*(_address(p.get("address") or {}) for p in places)),
        description=body,
        posted_at=job.get("datePosted"),
        employment_type=_join(*contract) if isinstance(contract, list) else contract,
        external_id=str((job.get("identifier") or {}).get("value") or "") or None,
    )


def _softgarden(client: httpx.Client, url: str) -> list[Vacancy]:
    data = _fetch(client, url).json()
    items = _rows(data, "dataFeedElement")
    if len(items) != data["numberOfItems"]:
        raise ValueError("Incomplete Softgarden data feed")
    return [
        _structured(job, job.get("url") or job["@id"].partition("#")[0])
        for job in (row["item"] for row in items)
    ]


def _pinpoint(client: httpx.Client, url: str) -> list[Vacancy]:
    vacancies = []
    for job in _rows(_fetch(client, url).json(), "data"):
        parts = [job["description"]]
        for key in ("key_responsibilities", "skills_knowledge_expertise", "benefits"):
            if job.get(key):
                parts.extend([job.get(key + "_header"), job[key]])
        vacancies.append(
            Vacancy(
                title=job["title"],
                url=job["url"],
                location=job["location"].get("city") or job["location"]["name"],
                description=_join(*parts, sep="\n"),
                employment_type=job.get("employment_type_text"),
                external_id=job["id"],
            )
        )
    return vacancies


def _sitemap(client: httpx.Client, url: str) -> list[str]:
    doc = etree.fromstring(
        _fetch(client, url).content, etree.XMLParser(resolve_entities=False, no_network=True)
    )
    if etree.QName(doc).localname != "urlset":
        raise ValueError("Expected a job sitemap")
    links = [e.text for e in doc.findall("{*}url/{*}loc")]
    if any(urlsplit(link)[:2] != urlsplit(url)[:2] for link in links):
        raise ValueError("Unexpected job sitemap host")
    return list(dict.fromkeys(links))


def _srtechnics(client: httpx.Client, url: str) -> list[Vacancy]:
    def detail(link):
        return _structured(_posting(html.fromstring(_fetch(client, link).text)), link)

    return _parallel(_sitemap(client, url), detail)


def _ipt(client: httpx.Client, url: str) -> list[Vacancy]:
    def detail(link):
        page = html.fromstring(_fetch(client, link).text)
        title = page.xpath("//header//h1")[0]
        sections = page.cssselect("main .ckedit")
        if not sections:
            raise ValueError("Missing ipt vacancy description")
        body = "\n".join(
            html.tostring(p, encoding="unicode") for p in [title.getparent(), *sections]
        )
        # The ipt page lists the customer's possible offices in the Hard Facts.
        facts = " ".join(
            p.text_content()
            for s in sections
            for p in s.xpath(".//li")
            if "Arbeitsort" in p.text_content()
        )
        locations = re.findall(
            r"Zürich|Luzern|Basel|Bern|St\. Gallen", facts.replace("Bärn", "Bern")
        )
        return Vacancy(
            title=title.text_content(),
            url=link,
            location=_join(*locations) or "Switzerland",
            description=body,
        )

    return _parallel(_sitemap(client, url), detail)


def _luxoft(client: httpx.Client, url: str) -> list[Vacancy]:
    links = {}
    number = 1
    while True:
        page = html.fromstring(_fetch(client, httpx.URL(url).copy_set_param("page", number)).text)
        paths = page.xpath('//a[@class="jobs__list__job"]/@href')
        expected = int(re.search(r"(\d+)\s+open roles?", page.text_content())[1])
        before = len(links)
        links.update((path, None) for path in paths if path.startswith("/jobs/"))
        if len(links) == expected:
            break
        if len(links) == before or len(links) > expected:
            raise ValueError("Incomplete Luxoft career page")
        number += 1

    def detail(path):
        link = urljoin(url, path)
        return _structured(_posting(html.fromstring(_fetch(client, link).text)), link)

    return _parallel(links, detail)


def _lgt(client: httpx.Client, url: str) -> list[Vacancy]:
    links = {}
    page = last = 0
    while page <= last:
        doc = html.fromstring(_fetch(client, httpx.URL(url).copy_set_param("pageNum", page)).text)
        cards = doc.cssselect(".lgt-teaser--job")
        if not cards:
            raise ValueError("Missing LGT vacancy list")
        for card in cards:
            title = card.cssselect(".lgt-teaser__title-link")[0]
            location = _join(
                *(p.text_content() for p in card.cssselect(".lgt-teaser__location-item"))
            )
            if swiss_location(location):
                links[urljoin(url, title.get("href"))] = (title.text_content().strip(), location)
        for href in doc.xpath('//a[contains(@href,"jobSearch?")]/@href'):
            last = max(last, int(httpx.URL(href).params.get("pageNum", 0)))
        page += 1

    def detail(link):
        doc = html.fromstring(_fetch(client, link).text)
        body = "\n".join(
            html.tostring(b, encoding="unicode") for b in doc.cssselect("main > .lgt-intro")
        )
        apply = doc.xpath('//a[contains(@href,"/apply")]/@href')
        title, location = links[link]
        return Vacancy(title, link, location, body, apply[0] if apply else None)

    return _parallel(links, detail)


def _hitachi(client: httpx.Client, url: str) -> list[Vacancy]:
    jobs = {}
    while True:
        board = httpx.URL(url).copy_set_param("offset", len(jobs))
        page = _fetch(client, board).json()
        items = _rows(page, "items")
        before = len(jobs)
        for item in items:
            if urlsplit(item["url"])[:2] != urlsplit(url)[:2]:
                raise ValueError("Unexpected Hitachi Energy detail URL")
            jobs[item["url"]] = item
        if len(jobs) == page["totalNumber"]:
            break
        if len(jobs) != before + len(items) or not items or len(jobs) > page["totalNumber"]:
            raise ValueError("Incomplete Hitachi Energy vacancy catalog")

    def detail(link):
        item = jobs[link]
        doc = html.fromstring(_fetch(client, link).text)
        description = doc.find_class("cmp-job-details__description-block")
        return Vacancy(
            title=item["title"],
            url=link,
            location=item["location"],
            description="\n".join(html.tostring(b, encoding="unicode") for b in description),
            apply_url=item.get("applyNowUrl"),
            external_id=link.rsplit("/", 1)[-1],
            posted_at=item.get("publicationDate"),
            employment_type=item.get("jobType"),
        )

    return _parallel(jobs, detail)


def _eightfold(client: httpx.Client, url: str) -> list[Vacancy]:
    board = httpx.URL(url)
    ids = {}
    while True:
        page = _fetch(client, board.copy_set_param("start", len(ids))).json()["data"]
        rows = _rows(page, "positions")
        before = len(ids)
        ids.update((int(p["id"]), None) for p in rows)
        if len(ids) == page["count"]:
            break
        if not rows or len(ids) != before + len(rows) or len(ids) > page["count"]:
            raise ValueError("Incomplete Eightfold catalog")

    def detail(key):
        params = {"domain": board.params["domain"], "position_id": key}
        response = client.get(urljoin(url, "position_details"), params=params)
        job = response.raise_for_status().json()["data"]
        return Vacancy(
            title=job["name"],
            url=job["publicUrl"],
            location=_join(*job["locations"]),
            description=job["jobDescription"],
            external_id=job["displayJobId"],
        )

    return _parallel(ids, detail)


def _phenom(client: httpx.Client, url: str) -> list[Vacancy]:
    page = _fetch(client, url).text

    def field(name: str) -> str:
        match = re.search(rf'"{name}"\s*:\s*"([^"]+)"', page)
        if not match:
            raise ValueError(f"Missing Phenom form field {name}")
        return match[1]

    payload = {
        "lang": field("locale"),
        "country": field("country"),
        "pageId": field("pageId"),
        "pageName": "search-results",
        "pageType": "default",
        "siteType": "external",
        "ddoKey": "refineSearch",
        "deviceType": "desktop",
        "all_fields": ["country", "city"],
        "size": 25,
        "jobs": True,
        "counts": True,
        "clearAll": False,
        "jdsource": "facets",
        "isSliderEnable": False,
        "forceSpellCheck": True,
        "selected_fields": {"country": ["Switzerland"]},
        "sortBy": "Most relevant",
        "global": True,
        "keywords": "",
    }
    headers = {"X-CSRF-TOKEN": field("csrfToken"), "Referer": url}
    jobs = {}
    while True:
        response = client.post(
            urljoin(url, "/widgets"), headers=headers, json={**payload, "from": len(jobs)}
        )
        result = response.raise_for_status().json()["refineSearch"]
        rows = _rows(result["data"], "jobs")
        before = len(jobs)
        jobs.update((row["jobSeqNo"], row) for row in rows)
        if result["status"] != 200 or len(jobs) != before + len(rows):
            raise ValueError("Invalid Phenom search page")
        if len(jobs) == result["totalHits"]:
            break
        if not rows or len(jobs) > result["totalHits"]:
            raise ValueError("Incomplete Phenom job catalog")

    def detail(key):
        job = jobs[key]
        link = urljoin(url, f"job/{key}")
        doc = html.fromstring(_fetch(client, link).text)
        vacancy = _posting(doc)
        return Vacancy(
            title=job["title"],
            url=link,
            apply_url=job.get("applyUrl"),
            location=_join(*(job.get("multi_location") or [job.get("location")])),
            description=vacancy["description"],
            external_id=key,
            posted_at=job.get("postedDate"),
            employment_type=job.get("jobType"),
        )

    return _parallel(jobs, detail)


def _bmw(client: httpx.Client, url: str) -> list[Vacancy]:
    page = html.fromstring(_fetch(client, url).text)
    path = page.xpath("//*[@data-jobfinder-path]/@data-jobfinder-path")[0]
    endpoint = url.removesuffix(".html") + path
    jobs = {}
    while True:
        params = {"filterSearch": "location_CH", "rowIndex": len(jobs), "blockCount": 50}
        table = html.fromstring(client.get(endpoint, params=params).raise_for_status().text)
        total = int(table.get("data-counter"))
        before = len(jobs)
        for link in table.find_class("grp-jobfinder__link-jobdescription"):
            href = link.get("href")
            if not href.startswith("/ch/de/jobfinder/"):
                raise ValueError("Unexpected BMW job URL")
            jobs[urljoin(url, href)] = link.xpath(".//*[@data-job-title]")[0].attrib
        if len(jobs) == total:
            break
        if len(jobs) <= before or len(jobs) > total:
            raise ValueError("Incomplete BMW job listing")

    def detail(link):
        item = jobs[link]
        doc = html.fromstring(_fetch(client, link).text)
        body = doc.find_class("grp-jobdescription__content")[0]
        apply = doc.xpath('//a[contains(@href,"career_job_req_id=")]/@href')
        return Vacancy(
            clean_text(item["data-job-title"]),
            link,
            item["data-job-location"],
            html.tostring(body, encoding="unicode"),
            apply[0] if apply else None,
            company=item.get("data-job-legal-entity"),
            employment_type=item.get("data-job-type"),
        )

    return _parallel(jobs, detail)


def _thoughtworks(client: httpx.Client, url: str) -> list[Vacancy]:
    jobs = _rows(_fetch(client, urljoin(url, "/rest/careersv2/jobs")).json(), "jobs")

    def detail(job):
        key = job["sourceSystemId"]
        link = f"{url}/{key}"
        doc = html.fromstring(_fetch(client, link).text)
        body = doc.find_class("cmp-job-details__main")[0]
        return Vacancy(
            job["name"],
            link,
            _join(job["location"], job["country"], sep=", "),
            html.tostring(body, encoding="unicode"),
            external_id=key,
        )

    return _parallel([j for j in jobs if swiss_location(j["country"])], detail)


def _breezy(client: httpx.Client, url: str) -> list[Vacancy]:
    jobs = _rows(_fetch(client, url).json())
    vacancies = []
    for job in jobs:
        location = job["location"]["name"]
        if not swiss_location(location):
            continue
        link = job["url"]
        if urlsplit(link)[:2] != urlsplit(url)[:2]:
            raise ValueError("Unexpected Breezy vacancy host")
        description = job.get("description")
        if not description:
            description = _posting(html.fromstring(_fetch(client, link).text))["description"]
        vacancies.append(Vacancy(job["name"], link, location, description, external_id=job["id"]))
    return vacancies


def _all_pages(fetch, id_field: str) -> list[dict]:
    jobs = {}
    page = 1
    while True:
        before = len(jobs)
        total, rows = fetch(page, before)
        jobs.update((row[id_field], row) for row in rows)
        if len(jobs) == total:
            return list(jobs.values())
        if len(jobs) <= before or len(jobs) > total:
            raise ValueError("Incomplete or repeated vacancy page")
        page += 1


def _mckinsey(client: httpx.Client, url: str) -> list[Vacancy]:
    page = html.fromstring(_fetch(client, url).text)
    config = json.loads(page.get_element_by_id("__NEXT_DATA__").text)["runtimeConfig"]
    gateway = config["GLOBAL_SEARCH_API_GATEWAY_ID"]
    if not re.fullmatch(r"[a-zA-Z0-9]+", gateway):
        raise ValueError("Unexpected McKinsey search gateway")
    endpoint = f"https://gateway.mckinsey.com/apigw-{gateway}/v1/api/jobs/search"

    def fetch(number, offset):
        # McKinsey uses 1-based page numbers for start.
        params = {"pageSize": 25, "start": number, "lang": "en", "countries": "Switzerland"}
        data = client.get(endpoint, params=params).raise_for_status().json()
        if data.get("httpStatus") != "OK":
            raise ValueError("Unexpected McKinsey search result")
        return data["numFound"], _rows(data, "docs") if data["numFound"] else []

    jobs = []
    for item in _all_pages(fetch, "jobID"):
        body = _join(
            item.get("whoYouWillWorkWith"),
            item.get("whatYouWillDo"),
            item.get("yourBackground"),
            sep="\n",
        )
        cities = [c for c in item["cities"] if swiss_location(c)]
        jobs.append(
            Vacancy(
                item["title"],
                url.rstrip("/") + "/jobs/" + item["friendlyURL"],
                _join(*cities) or "Switzerland",
                body,
                item.get("jobApplyURL"),
                external_id=item["jobID"],
            )
        )
    return jobs


def _epam(client: httpx.Client, url: str) -> list[Vacancy]:
    endpoint = urljoin(url, "/api/jobs/v2/search/careers-i18n")

    def fetch(number, offset):
        # The country facet expects EPAM's own Switzerland ID.
        params = {
            "lang": "en",
            "websiteLocale": "en-us",
            "facets": "country=4000741400009107797",
            "sortBy": "relevance;relocation=asc",
            "size": 25,
            "from": offset,
        }
        result = client.get(endpoint, params=params).raise_for_status().json()["data"]
        return result["total"], _rows(result, "jobs")

    jobs = []
    for item in _all_pages(fetch, "unique_id"):
        cities = [
            p["name"] for p in item.get("city") or [] if p["country"]["name"] == "Switzerland"
        ]
        body = [item["description"]]
        for key, values in (item.get("category") or {}).items():
            if values:
                body.append(key.replace("_", " ").capitalize())
                body.extend(values if isinstance(values, list) else [values])
        for section in ("benefits", "disclaimers"):
            for block in item.get(section) or []:
                countries = block.get("country") or []
                if not countries or any(c["name"] == "Switzerland" for c in countries):
                    body.append(block.get("content"))
        jobs.append(
            Vacancy(
                item["name"],
                urljoin(url, item["seo"]["url"]),
                _join(*cities, "Switzerland"),
                _join(*body, sep="\n"),
                external_id=item["unique_id"],
                posted_at=item.get("created_at"),
            )
        )
    return jobs


def _publicis(client: httpx.Client, url: str) -> list[Vacancy]:
    endpoint = urljoin(url, "/bin/ps-redesign/careersJobsearch")

    def fetch(number, offset):
        params = {
            "searchType": "/search",
            "lang": "en",
            "q": "",
            "rows": 100,
            "start": offset,
            "facetFields": "countryName,city,teams,experienceLevel,remote,typeOfEmployment",
        }
        page = client.get(endpoint, params=params).raise_for_status().json()["response"]
        return page["numFound"], _rows(page, "docs")

    def detail(item):
        path = item["jobDetailUrl"]
        if not path.startswith("/job-details/"):
            raise ValueError("Unexpected Publicis job URL")
        link = urljoin(url, path)
        data = _posting(html.fromstring(_fetch(client, link).text))
        return Vacancy(
            item["name"],
            link,
            item["displayLocation"],
            data["description"],
            item.get("jobUrl"),
            external_id=item["id"],
            posted_at=item.get("releasedDate"),
        )

    return _parallel(
        [j for j in _all_pages(fetch, "id") if swiss_location(j["countryName"])], detail
    )


def collect(source: Source, client: httpx.Client) -> list[Vacancy]:
    reader = {
        "pinpoint": _pinpoint,
        "softgarden": _softgarden,
        "ipt": _ipt,
        "srtechnics": _srtechnics,
        "luxoft": _luxoft,
        "lgt": _lgt,
        "hitachi": _hitachi,
        "eightfold": _eightfold,
        "phenom": _phenom,
        "bmw": _bmw,
        "thoughtworks": _thoughtworks,
        "breezy": _breezy,
        "mckinsey": _mckinsey,
        "epam": _epam,
        "publicis": _publicis,
    }[source.options["provider"]]
    items = reader(client, source.options.get("feed_url", source.url))
    jobs = [item for item in items if swiss_location(item.location)]
    if any(not (job.title and job.url and clean_text(job.description)) for job in jobs):
        raise ValueError(f"Incomplete vacancy on {source.name}")
    return jobs
