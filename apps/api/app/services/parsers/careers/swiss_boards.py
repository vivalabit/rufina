"""Public employer feeds and Swiss job boards with custom pagination."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from html import unescape
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html

from .common import Source, Vacancy, clean_text, swiss_location


def umantis(source: Source, client: httpx.Client) -> list[Vacancy]:
    url = source.options["board"]
    links = {}
    page = 1
    while True:
        response = client.get(url).raise_for_status()
        doc = html.fromstring(response.text)
        entries = doc.xpath('//a[contains(@href,"/Description/")]')
        if not entries:
            if (
                links
                or "There are no entries" in doc.text_content()
                or "keine Einträge" in doc.text_content()
            ):
                break
            raise ValueError("Missing umantis vacancy list")
        before = len(links)
        for entry in entries:
            link = urljoin(str(response.url), entry.get("href"))
            if urlsplit(link).hostname != response.url.host:
                raise ValueError("Invalid umantis job link")
            links[link] = " ".join(entry.text_content().split())
        if len(links) == before:
            raise ValueError("Repeated umantis results page")
        navigation = doc.xpath("//table-navigation/@initial-data-string")
        if not navigation:
            break
        nav = json.loads(navigation[0])
        total = nav.get("TableTotalLines")
        if total is not None and int(nav["TableTo"]) >= int(total):
            break
        following = nav.get("NextLink", {}).get("EnhancedUrl")
        if not following:
            break
        if not following.startswith("?") or int(nav["TableCurrentPage"]) != page:
            raise ValueError("Invalid umantis pagination")
        page += 1
        url = urljoin(url, unescape(following))

    def detail(link: str) -> Vacancy:
        page = html.document_fromstring(client.get(link).raise_for_status().text)
        apply = page.xpath('//a[contains(@href,"/Application/")]/@href')
        if not apply:
            raise ValueError(f"Missing umantis job details: {link}")
        title = page.xpath("//h1")
        return Vacancy(
            title=" ".join(title[0].text_content().split()) if title else links[link],
            url=link,
            location=source.options["location"],
            description=clean_text(html.tostring(page.body, encoding="unicode")),
            apply_url=urljoin(link, apply[0]),
            external_id=link.split("/Vacancies/")[1].split("/")[0],
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(detail, links))


def dvinci(source: Source, client: httpx.Client) -> list[Vacancy]:
    jobs = client.get(source.options["board"]).raise_for_status().json()
    rows = []
    for job in jobs:
        opening = job["jobOpening"]
        locations = opening.get("locations") or []
        swiss = ", ".join(p["name"] for p in locations if p["country"]["isoA2"] == "CH")
        if not swiss:
            continue
        fields = ("introduction", "tasks", "profile", "weOffer", "closingText")
        rows.append(
            Vacancy(
                title=job["position"],
                url=job["jobPublicationURL"],
                location=swiss,
                description="\n".join(job[key] for key in fields if job.get(key)),
                apply_url=job["applicationFormURL"],
                external_id=str(job["id"]),
                posted_at=job["startDate"],
            )
        )
    return rows


def _publicjobs(source: Source, client: httpx.Client):

    text = client.get(source.url).raise_for_status().text
    params = {key: re.search(rf'{key}\s*:\s*"([^"]+)"', text)[1] for key in ("kdNr", "searchHash")}
    page = 1
    while True:
        result = (
            client.post(
                "https://www.publicjobs.ch/widget",
                data={**params, "page": page, "limit": 100, "language": "de"},
            )
            .raise_for_status()
            .json()
        )
        if not result["success"]:
            raise ValueError("Publicjobs widget unavailable")
        for item in result["data"]:
            yield Vacancy(item["job_title"], item["job_detail_url"], item["org_city"], "")
        if not result["next_limit_from"]:
            break
        page += 1


def _noser(source: Source, client: httpx.Client):
    for level in (1, 2):
        data = (
            client.get(source.options["board"], params={"l": "", "c": "", "e": level, "s": ""})
            .raise_for_status()
            .json()
        )
        places = dict(zip(data["jobLocationSlugs"], data["jobLocationTitles"], strict=True))
        for title, url, locations in zip(
            data["jobTitles"], data["jobLinks"], data["jobLocations"], strict=True
        ):
            location = ", ".join(places[c] for c in locations.split(",") if c in places)
            yield Vacancy(clean_text(title), url, location, "")


def _puzzle(source: Source, client: httpx.Client):
    page = 0
    while True:
        data = (
            client.get(
                source.options["board"],
                params={"lang": "de", "per_page": 12, "page": page, "offset": 0},
            )
            .raise_for_status()
            .json()
        )
        for item in data["posts"]:
            card = html.fromstring(item["content"])
            loc = card.cssselect(".tabs__item")[0].text_content().strip()
            yield Vacancy(item["post"]["post_title"], card.get("href"), loc, "")
        if page >= data["last_page"]:
            break
        page += 1


def _custom_list(source: Source, client: httpx.Client):

    platform = source.options["platform"]
    if platform == "publicjobs":
        yield from _publicjobs(source, client)
        return
    if platform == "noser":
        yield from _noser(source, client)
        return
    if platform == "puzzle":
        yield from _puzzle(source, client)
        return
    board = source.options.get("board", source.url)
    response = client.get(board).raise_for_status()
    if platform == "pom":
        for row in response.json()["jobs"]:
            if row["type"] == "job" and swiss_location(row["job_location"]):
                yield Vacancy(row["title"], row["link"], row["job_location"], "")
        return
    if platform == "oneconsult":
        match = re.search(r'\blist:\s*(?=\[\{"id":)', response.text)
        if not match:
            raise ValueError("Missing Oneconsult job categories")
        categories = json.JSONDecoder().raw_decode(response.text[match.end() :])[0]
        for cat in categories:
            for row in cat["posts"]:
                loc = row["metadata"]["location"]
                if swiss_location(loc) and "spontanbewerbung" not in row["permalink"].lower():
                    yield Vacancy(clean_text(row["post_title"]), row["permalink"], loc, "")
        return
    doc = html.fromstring(response.text)
    if platform == "wingd":
        # The board has two HTML roots. Absolute XPath finds the job list in the second.
        tiles = doc.xpath("//li[@data-url]")
        if len(tiles) != int(doc.xpath('//*[@id="job-tile-list"]/@data-record-returned')[0]):
            raise ValueError("Truncated WinGD job list")
        for tile in tiles:
            place = tile.xpath('.//*[contains(@id,"desktop-section-location-value")]')[
                0
            ].text_content()
            title = tile.xpath(".//a[@href]")[0].text_content()
            yield Vacancy(title.strip(), urljoin(board, tile.get("data-url")), place.strip(), "")
    elif platform == "digicomp":
        for anchor in doc.xpath('//main//a[contains(@href,"/jobs-fuer-mitarbeitende/a0")]'):
            yield Vacancy(
                anchor.text_content().strip(), urljoin(board, anchor.get("href")), "Schweiz", ""
            )
    else:
        raise ValueError(f"Unknown board {platform}")


def custom(source: Source, client: httpx.Client) -> list[Vacancy]:
    platform = source.options["platform"]
    records = {r.url: r for r in _custom_list(source, client)}
    if not records and platform in {"digicomp", "wingd"}:
        raise ValueError("Missing job cards")

    def detail(record: Vacancy) -> Vacancy:

        if urlsplit(record.url).netloc != source.options.get("host", urlsplit(source.url).netloc):
            raise ValueError("Unexpected job host")
        page = html.fromstring(client.get(record.url).raise_for_status().text)
        sections = page.xpath(source.options.get("content", "//main"))
        if not sections:
            raise ValueError(f"Missing description for {record.url}")
        for node in page.xpath("//form|//script|//style|//noscript|//svg"):
            node.drop_tree()
        body = "\n".join(clean_text(html.tostring(node, encoding="unicode")) for node in sections)
        if len(body) < 100:
            raise ValueError(f"Empty description for {record.url}")
        if platform == "digicomp":
            location = re.search(r"\b(Bern|Zürich|Luzern|Basel|St\. Gallen)\b", record.title)
            if not location:
                location = re.search(r"Arbeitsplatz im Herzen von (\w+)", body)
            if location:
                record = replace(record, location=location[1])
        apply = page.xpath(
            '//a[contains(@href,"/apply/") or contains(@href,"/job-opening/")]/@href'
        )
        return replace(
            record, description=body, apply_url=urljoin(record.url, apply[0]) if apply else None
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(detail, records.values()))
