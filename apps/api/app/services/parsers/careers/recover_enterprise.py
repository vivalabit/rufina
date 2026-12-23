"""Public Swiss listings on employer-specific job search pages."""

import re
from concurrent.futures import ThreadPoolExecutor

import httpx
from lxml import html

from ..scrapling_client import ScraplingClient
from . import pages
from .common import Source, Vacancy, clean_text, document, swiss_location


def _sygnum(client: ScraplingClient, link: str, title: str, location: str) -> Vacancy:
    # The JSON-LD description is a template. The real job, requirements and
    # benefits are inside the public Salesforce form, including multiple tables.
    page = document(client.get(link))
    bodies = page.cssselect(".pbBody")
    if len(bodies) != 1:
        raise ValueError("Missing Sygnum vacancy description")
    description = clean_text(html.tostring(bodies[0], encoding="unicode"))
    return Vacancy(title, link, location, description)


def _infosys(client: ScraplingClient, link: str, title: str, location: str) -> Vacancy:
    page = document(client.get(link))
    # The first Apply button navigates to a global directory. The second
    # offers a direct application for this requisition.
    key = link.rsplit("/", 1)[1]
    path = f"/global-careers/company-job/apply/reqid/{key}"
    apply = httpx.URL(link).join(path)
    links = page.xpath("//a/@href")
    description = (
        pages._body(page, ".job-desc-wrapper") if page.cssselect(".job-desc-wrapper") else ""
    )
    return Vacancy(
        title,
        link,
        location,
        description,
        apply_url=str(apply) if str(apply) in links or path in links else None,
        external_id=key,
    )


def _catalog(source: Source, client: ScraplingClient) -> list[Vacancy]:
    platform = source.options["platform"]
    options = source.options
    board = httpx.URL(options.get("board", source.url))
    links = {}
    page = 1
    total = None
    while True:
        url = board if page == 1 else board.copy_set_param("page", page)
        if platform == "infosys":
            result = client.dynamic(str(url), wait_selector=".ais-Stats-text", wait=500)
        elif platform == "sygnum":
            result = client.dynamic(str(url), wait_selector='.careers-block[data-loading="0"]')
        else:
            result = client.get(url)
        root = document(result)
        if platform == "sygnum":
            # The widget includes a hidden empty state even while loading.
            blocks = root.cssselect('.careers-block[data-loading="0"]')
            if len(blocks) != 1:
                raise ValueError("Sygnum vacancy widget did not load")
            block = blocks[0]
            if block.get("data-have-rows") == "0" and block.cssselect(
                ".careers-block__results-empty"
            ):
                return []
            if block.get("data-have-rows") != "1":
                raise ValueError("Sygnum vacancy widget did not load")
            links = pages._links(root, str(result.url), options)
            if not links or any(not title or not place for title, place in links.values()):
                raise ValueError("Missing Sygnum vacancy links")
            links = {k: v for k, v in links.items() if swiss_location(v[1])}
            if not links:
                return []
            break
        last_result = None
        if platform == "alten":
            expected = int(pages._first(root, ".wp-block-jobboard-filter__counts span"))
        else:
            selector = ".ais-Stats-text" if platform == "infosys" else ".job-count"
            label = pages._first(root, selector)
            count = re.search(
                r"(?:Showing|Displaying) (\d+) to (\d+) of (\d+) matching jobs?", label
            )
            if not count:
                raise ValueError(f"Unverified vacancy list: {label}")
            first_result, last_result, expected = map(int, count.groups())
            if first_result != (len(links) + 1 if expected else 0):
                raise ValueError(f"Unexpected vacancy offset: {label}")
        if total is None:
            total = expected
        before = len(links)
        links.update(pages._links(root, str(result.url), options))
        if expected != total or len(links) > total:
            raise ValueError("Inconsistent job count")
        if last_result is not None and last_result != len(links):
            raise ValueError("Incomplete job list page")
        if len(links) == total:
            if total == 0:
                return []
            break
        if len(links) == before:
            raise ValueError("Missing or repeated job listings")
        page += 1

    def read(link: str) -> Vacancy:
        if platform == "sygnum":
            return _sygnum(client, link, *links[link])
        if platform == "infosys":
            return _infosys(client, link, *links[link])
        return pages._detail(client, link, options, *links[link])

    with ThreadPoolExecutor(max_workers=2) as pool:
        return pages._checked(list(pool.map(read, links)), root, options)


def _tcs(client: ScraplingClient) -> list[Vacancy]:
    # The Swiss iBegin search is a browser widget with regular and walk-in
    # jobs. Only its explicit no-results message confirms an empty board.
    site = httpx.URL("https://ibegin.tcsapps.com/candidate/next/en-CH/jobs/search")
    links: dict[str, None] = {}
    page = 1
    while True:
        query = {
            "page": page,
            "size": 10,
            "regular": "true",
            "walkin": "true",
            "sort": "relevance desc",
        }
        response = client.dynamic(
            str(site.copy_merge_params(query)),
            wait_selector='ib-job-card, [data-testid="nojobs-message"]',
        )
        root = document(response)
        if (
            root.cssselect('[data-testid="nojobs-message"]')
            and not links
            and not root.cssselect("ib-job-card")
        ):
            return []
        label = re.search(r"(\d+) Results?\s+(\d+)\s*[–-]\s*(\d+) of (\d+)", pages._text(root))
        if not label or label[1] != label[4] or int(label[2]) != len(links) + 1:
            raise ValueError("Unexpected TCS vacancy count")
        for item in root.cssselect('ib-job-card a[data-testid="job-link"]'):
            link = site.join(item.get("href", ""))
            if (
                link.scheme != "https"
                or link.host != site.host
                or not re.fullmatch(r"/candidate/next/en-CH/jobs/\d+[A-Z]", link.path)
            ):
                raise ValueError("Unexpected TCS job link")
            links[str(link)] = None
        if len(links) != int(label[3]) or int(label[3]) < int(label[2]):
            raise ValueError("Incomplete TCS listings")
        if len(links) == int(label[4]):
            break
        page += 1

    jobs = []
    for url in links:
        detail = document(client.dynamic(url, wait_selector='[data-testid="card-description"]'))
        title = pages._first(detail, '[data-testid="job-description-title"]')
        city = pages._first(detail, '[data-testid="card-header"] [data-testid="location"]')
        bodies = detail.cssselect('[data-testid="card-description"]')
        if len(bodies) != 1:
            raise ValueError("Missing TCS job description")
        body = bodies[0]
        description = clean_text(html.tostring(body, encoding="unicode"))
        jobs.append(
            Vacancy(title, url, city.partition(":")[2].strip() or "Switzerland", description)
        )
    return pages._checked(jobs, root, {})


def collect(source: Source, client: ScraplingClient) -> list[Vacancy]:
    if source.options["platform"] == "tcs":
        return _tcs(client)
    if source.options["platform"] not in {"alten", "servicenow", "infosys", "sygnum"}:
        raise ValueError("Unknown enterprise career site")
    return _catalog(source, client)
