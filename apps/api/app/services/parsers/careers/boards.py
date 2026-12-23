"""Employer job boards whose results are populated by client-side widgets."""

import json
import re
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html
from scrapling import Selector

from ..companies import electrosuisse
from .common import Source, Vacancy, clean_text, swiss_location


def _zoho(source: Source, client: httpx.Client) -> list[Vacancy]:
    # Zoho renders the list client-side from a JSON array in a hidden input.
    # The array includes the full descriptions, also for off-screen cards.
    board = source.options["board"].rstrip("/")
    doc = html.fromstring(client.get(board).raise_for_status().text)
    encoded = doc.xpath('//input[@id="jobs"]/@value')
    if len(encoded) != 1:
        raise ValueError("Missing Zoho Recruit job list")
    records = json.loads(encoded[0])
    if not isinstance(records, list):
        raise TypeError("Invalid Zoho Recruit job list")
    jobs = []
    for row in records:
        if not row.get("Publish", True):
            continue
        places = dict.fromkeys(row.get(k) for k in ("City", "State", "Country") if row.get(k))
        location = ", ".join(places)
        if not swiss_location(location):
            continue
        key = str(row["id"])
        if not key.isdigit():
            raise ValueError("Invalid Zoho Recruit posting ID")
        jobs.append(
            Vacancy(
                title=row["Posting_Title"],
                url=f"{board}/{key}",
                location=location,
                description=row["Job_Description"],
                employment_type=row.get("Job_Type"),
                posted_at=row.get("Date_Opened"),
                external_id=key,
            )
        )
    return jobs


def _ostendis(source: Source, client: httpx.Client) -> list[Vacancy]:
    doc = html.fromstring(client.get(source.url).raise_for_status().text)
    tokens = doc.xpath('//script[@id="ostendisLoader"]/@data-token')
    if not tokens or not re.fullmatch(r"[0-9a-f]{32}", tokens[0]):
        raise ValueError("Missing Ostendis job publisher")
    url = f"https://odm.ostendis.com/ojp/data/v56/jobs/{tokens[0]}/DE"
    catalog = client.get(url).raise_for_status().json()
    if catalog["error"].get("message"):
        raise ValueError("Ostendis job publisher returned an error")
    jobs = []
    for row in catalog["jobs"]:
        link = row["detail"]
        if urlsplit(link).hostname != source.options["job_host"]:
            raise ValueError("Unexpected Ostendis job host")
        doc = Selector(client.get(link).raise_for_status().text)
        postings = list(electrosuisse.extract_job_posting_schemas(doc))
        if len(postings) != 1:
            raise ValueError("Missing Ostendis vacancy details")
        posting = postings[0]
        # iWay leaves the city/country blank in the widget, but publishes a
        # full postal address and the actual application link on each ad.
        location = electrosuisse.extract_swiss_location(posting["jobLocation"])
        if not location:
            continue
        apply = doc.css('a[href*="bewerben"]::attr(href)').get()
        jobs.append(
            Vacancy(
                title=row["title"],
                url=link,
                location=location["label"],
                description=posting["description"],
                apply_url=urljoin(link, apply) if apply else None,
                company=row.get("company"),
                posted_at=posting.get("datePosted"),
                external_id=str(row["id"]),
            )
        )
    return jobs


def _pinus(source: Source, client: httpx.Client) -> list[Vacancy]:
    endpoint = urljoin(source.url, "/wp-json/pinus/v1/list/archive")
    # The site's “load more” button requests the entire prefix, with nine
    # more items per click. Stop as soon as the response is shorter.
    records = {}
    amount = 9
    while True:
        params = {"type": "job", "search": "", "selected_category": "category_0", "amount": amount}
        items = client.post(endpoint, json=params).raise_for_status().json()["items"]
        for item in items:
            if item["type"] != "job" or not item["link"].startswith(source.url.rstrip("/") + "/"):
                raise ValueError("Unexpected item in PiNUS job archive")
            records[str(item["id"])] = item
        if len(records) != len(items) or len(items) > amount:
            raise ValueError("Inconsistent PiNUS job archive pagination")
        if len(items) < amount:
            break
        amount += 9

    jobs = []
    for key, item in records.items():
        url = item["link"]
        page = html.fromstring(client.get(url).raise_for_status().text)
        sections = page.xpath(
            '//main//div[contains(concat(" ",normalize-space(@class)," ")," text-block ")]'
        )
        description = "\n".join(
            clean_text(html.tostring(node, encoding="unicode")) for node in sections
        )
        title = clean_text(item["title"])
        location = re.search(r"(?:für|in|Arbeitsort:)\s+([^\n,]+ [A-Z]{2})\b", title)
        jobs.append(
            Vacancy(
                title=" ".join(title.splitlines()),
                url=url,
                description=description,
                location=location.group(1) if location else "Switzerland",
                external_id=key,
            )
        )
    return jobs


def collect(source: Source, client: httpx.Client) -> list[Vacancy]:
    reader = {"zoho": _zoho, "ostendis": _ostendis, "pinus": _pinus}[source.options["platform"]]
    jobs = reader(source, client)
    if any(not job.title or not clean_text(job.description) for job in jobs):
        raise ValueError(f"{source.name} returned incomplete vacancy information")
    return jobs
