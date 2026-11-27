"""Public employer catalogs with embedded or dynamically rendered job details."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from urllib.parse import urljoin

from lxml import html

from ..companies import suva
from ..scrapling_client import ScraplingClient
from . import pages, swiss
from .common import Source, Vacancy, clean_text, swiss_location
from .common import document as _doc


def _content(node):
    return clean_text(html.tostring(node, encoding="unicode", with_tail=False))


def _solique(source: Source, client: ScraplingClient) -> list[Vacancy]:
    rows = []
    if source.options["platform"] == "planzer":
        payload = client.get("https://live.solique.ch/planzer/api/json/").raise_for_status().json()
        locations = {
            x["id"]: x["value"] for x in payload["additionalFields"]["workplace"]["values"]
        }
        for item in payload["jobs"]:
            key = item["workplace"]
            link = item["deepLink"]
            if not link.startswith("https://live.solique.ch/Microsites/"):
                raise ValueError("Unexpected Planzer ad URL")
            rows.append(
                Vacancy(
                    item["jobtitle"],
                    link,
                    locations.get(key, key),
                    "",
                    external_id=item["sPublicationId"],
                    posted_at=item.get("createDate"),
                )
            )
    else:
        base = "https://live.solique.ch/IPW/de/jobs/"
        data = client.get(base + "api/v1/data/").raise_for_status().json()
        for item in data["jobs"]:
            link = urljoin(base, item["link"])
            if not link.startswith(base):
                raise ValueError("Unexpected IPW ad URL")
            rows.append(
                Vacancy(
                    item["title"]["value"],
                    link,
                    item["location"]["value"],
                    "",
                    external_id=item["title"]["id"],
                    posted_at=item.get("dateModified2"),
                )
            )

    def detail(row, doc):
        apply = doc.xpath('//a[contains(@href,"/apply/") or contains(@href,"/Application/")]/@href')
        vacancy = swiss._solique_detail(row, doc)
        if len(clean_text(vacancy.description)) < 100:
            raise ValueError("Missing Solique job description")
        return replace(vacancy, apply_url=apply[0] if apply else vacancy.apply_url)

    return swiss._details(client, rows, detail)


def _jobylon(source: Source, client: ScraplingClient) -> list[Vacancy]:
    # Both divisions embed the full Angular widget dataset for each language.
    jobs = {}
    for division in ("innendienst", "aussendienst"):
        doc = _doc(client.get(urljoin(source.url, division + "/")))
        boards = set(
            doc.xpath(
                '//iframe[starts-with(@src,"https://cdn.jobylon.com/jobs/company-groups/502/embed/")]/@src'
            )
        )
        if not boards:
            raise ValueError(f"Missing Jobylon widget for {division}")
        for board in sorted(boards):
            widget = client.get(board).raise_for_status().text
            match = re.search(r"JBL\.embed_v2\['jobs'\]\s*=\s*\[(.*?)\];", widget, re.DOTALL)
            if not match:
                raise ValueError("Missing Jobylon job list")
            links = re.findall(
                r"\burl:\s*'(/jobs/(\d+)-[^']+/)'(.*?)(?=\burl:\s*'/jobs/|\Z)", match[1], re.DOTALL
            )
            if match[1].strip() and not links:
                raise ValueError("Missing Jobylon job links")
            for path, key, rest in links:
                # A sales territory may not have a specific Schema.org locality.
                region = re.search(r"locations_text:\s*'([^']*)'", rest)
                place = json.loads('"' + region[1] + '"') if region else ""
                jobs[key] = Vacancy(
                    "", "https://emp.jobylon.com" + path, place, "", external_id=key
                )

    def detail(row, doc):
        data = pages._schema(doc)
        apply = doc.xpath('//a[starts-with(@href,"/applications/jobs/")]/@href')
        return replace(
            row,
            title=data["title"],
            description=data["description"],
            location=pages._location(data) or row.location,
            posted_at=data.get("datePosted"),
            apply_url=urljoin(row.url, apply[0]) if apply else None,
        )

    results = swiss._details(client, list(jobs.values()), detail)
    if any(r.detail_error for r in results):
        raise ValueError("Incomplete Jobylon details")
    return results


def _aeb(source: Source, client: ScraplingClient) -> list[Vacancy]:
    results = []
    for url in (source.url, urljoin(source.url, "/de/arbeiten-bei-aeb/jobs.php")):
        doc = _doc(client.get(url))
        cards = doc.cssselect(".jobsList .entry.job")
        if not cards and not doc.cssselect(".jobsList .noJobsAvailable"):
            raise ValueError("Missing AEB job list")
        for card in cards:
            place = pages._first(card, ".location")
            if not place:
                raise ValueError("Missing AEB job location")
            if swiss_location(place):
                route = re.search(
                    r"window\.location\.href\s*=\s*'(/(?:de|en)/[^']+)'", card.get("onclick", "")
                )
                if not route:
                    raise ValueError("Missing AEB job URL")
                results.append(
                    pages._detail(
                        client,
                        urljoin(url, route[1]),
                        {"use_label": True, "body": "#blockContentInner"},
                        pages._first(card, "h4"),
                        place,
                    )
                )
    return results


def _monitor(source: Source, client: ScraplingClient) -> list[Vacancy]:
    kind = source.options["platform"]
    if kind == "asparagus":
        # This page places its <main> outside <body>.
        doc = _doc(client.get(source.url)).xpath("//main")[0]
        empty = "derzeit haben wir keine Vakanzen"
    else:
        empty = {
            "init7": "Zurzeit haben wir keine offenen Stellen",
            "upcircle": "No open positions at the moment",
        }[kind]
        doc = _doc(client.dynamic(source.url, wait=3500))
    return pages._structured_board(doc, source.url, {"empty": empty})


def _pi_load(page) -> str:
    page.wait_for_function(
        "() => [...document.querySelectorAll('.BW-WebPositionPage .LG-RichTextContent')].some(e => e.innerText.length > 100)",
        timeout=16000,
    )
    return "\n".join(
        page.locator(".BW-WebPositionPage .LG-RichTextContent").all_inner_texts()
    ).strip()


def _pi_details(client: ScraplingClient, rows: list[Vacancy]) -> list[Vacancy]:
    if not rows:
        return []
    details = []

    # PI-ASP selects a posting by URL fragment. Reset the document so a previous
    # posting cannot satisfy the readiness check while the widget is rerendering.
    def read(page):
        for index, row in enumerate(rows):
            if index:
                page.goto("about:blank")
                page.goto(row.url, wait_until="domcontentloaded")
            details.append(replace(row, description=_pi_load(page)))

    client.dynamic(rows[0].url, page_action=read, retries=1).raise_for_status()
    if len(details) != len(rows):
        raise ValueError(f"PI-ASP returned {len(details)} descriptions of {len(rows)}")
    return details


def _zollikerberg(source: Source, client: ScraplingClient) -> list[Vacancy]:
    rows = {}
    page = 1
    while True:
        url = source.url if page == 1 else f"{source.url.rstrip('/')}/page/{page}"
        response = client.get(url)
        doc = _doc(response)
        info = re.search(
            r'"currentPage":(\d+),"totalPages":(\d+),"paginationSlug":"page"',
            response.text.replace('\\"', '"'),
        )
        if not info or int(info[1]) != page:
            raise ValueError("Missing Zollikerberg pagination")
        cards = doc.xpath('//main//a[starts-with(@href,"https://stiftdia.pi-asp.de/")]')
        if not cards:
            raise ValueError("Missing Zollikerberg job cards")
        for anchor in cards:
            label = pages._first(anchor, "p")
            if "spontan" in anchor.text_content().casefold():
                continue
            link = anchor.get("href")
            key = re.search(r"#position,id=([-0-9a-f]{36})", link)
            if not key or not label:
                raise ValueError("Invalid Zollikerberg ad")
            rows[key[1]] = Vacancy(
                label,
                link,
                "Zollikerberg",
                "",
                company=pages._first(anchor, "span") or None,
                external_id=key[1],
            )
        if page == int(info[2]):
            break
        page += 1
    return _pi_details(client, list(rows.values()))


def _amberg(source: Source, client: ScraplingClient) -> list[Vacancy]:
    # The employer publishes a single board for the group with one section
    # per recruiting company. Other Amberg divisions are separate employers.
    doc = _doc(client.get(urljoin(source.url, "/career/job-offers")))
    groups = doc.xpath('//*[@x-show and contains(@x-show,"selectedGroup")]')
    if not groups or not any("Amberg Group" in node.get("x-show") for node in groups):
        raise ValueError("Missing Amberg group catalog")
    rows = []
    for group in groups:
        anchors = group.xpath('.//a[starts-with(@href,"https://sramber.pi-asp.de/")]')
        if not anchors:
            raise ValueError("Missing Amberg positions")
        if "Amberg Technologies" not in group.get("x-show"):
            continue
        for anchor in anchors:
            title = pages._first(anchor, ".font-bold")
            location = pages._first(anchor, "div.background-card > div:last-child")
            if not title or not location:
                raise ValueError("Invalid Amberg position")
            if swiss_location(location):
                rows.append(Vacancy(title, anchor.get("href"), location, ""))
    return _pi_details(client, rows)


def _schulthess(source: Source, client: ScraplingClient) -> list[Vacancy]:
    doc = _doc(client.get(source.url))
    portal = doc.xpath(
        '//a[starts-with(@href,"https://srschul.pi-asp.de/") and contains(@href,"#positions")]/@href'
    )[0]
    details = []
    complete = False

    def read(page):
        nonlocal complete
        rows = page.locator("tr[__gwt_row]")
        rows.first.wait_for(timeout=15000)
        total = re.search(r"(\d+) Einträge?", page.locator("body").inner_text())
        if not total or rows.count() != int(total[1]):
            raise ValueError("Incomplete Schulthess catalog")
        for row in rows.all():
            title, location, *_ = row.locator("td").all_inner_texts()
            if not (swiss_location(location) or location == "Wolfhausen"):
                continue
            with page.expect_popup(timeout=10000) as popup:
                row.locator("td").first.dblclick()
            tab = popup.value
            description = _pi_load(tab)
            if (
                not tab.url.startswith("https://srschul.pi-asp.de/")
                or "#position,id=" not in tab.url
            ):
                raise ValueError("Invalid PI-ASP job URL")
            details.append(Vacancy(title, tab.url, location, description))
            tab.close()
        complete = True

    client.dynamic(portal, page_action=read, retries=1).raise_for_status()
    if not complete:
        raise ValueError("Incomplete Schulthess job list")
    return details


def _tocco(source: Source, client: ScraplingClient) -> list[Vacancy]:
    jobs = []
    complete = False

    def read(page):
        nonlocal complete
        rows = page.locator(".x-grid3-row")
        rows.first.wait_for(timeout=16000)
        total = re.search(
            r"Anzeige Eintrag 1\s*-\s*\d+ von (\d+)",
            page.locator(".xtb-text")
            .filter(has_text="Anzeige Eintrag")
            .first.text_content(timeout=6000),
        )
        if not total or rows.count() != int(total[1]):
            raise ValueError("Incomplete Tocco job list")
        titles = rows.all_inner_texts()
        for title in titles:
            if "Spontanbewerbung" in title:
                continue
            rows.get_by_text(title, exact=True).first.dblclick(timeout=5000)
            detail = page.locator(".job_offer_details-value")
            detail.wait_for(timeout=10000)
            text = detail.inner_text()
            if title not in text or len(text) < 150 or "#detail&key=" not in page.url:
                raise ValueError("Missing Tocco description")
            jobs.append(Vacancy(title, page.url, "Zürich", text))
            if len(titles) > 1:
                page.go_back(wait_until="domcontentloaded")
        complete = True

    client.dynamic(source.url, page_action=read, retries=1).raise_for_status()
    if not complete:
        raise ValueError("Incomplete Tocco details")
    return jobs


def _swisssign(source: Source, client: ScraplingClient) -> list[Vacancy]:
    # The company=swisssign parameter is retained in the UI but ignored by
    # the search backend. Inspect the actual employer field in every locale.
    board = "https://job.post.ch/search?company=swisssign"
    records = {}
    for locale in ("de_DE", "fr_FR", "it_IT", "en_US"):
        form = client.get(
            board, params={"company": "swisssign", "locale": locale}
        ).raise_for_status()
        token = suva.CSRF_TOKEN_PATTERN.search(form.text)
        if not token:
            raise ValueError("Missing Swiss Post search form")
        query = {
            "locale": locale,
            "sortBy": "recent",
            "keywords": "",
            "skills": [],
            "brand": "",
            "categoryId": 0,
            "location": "",
            "facetFilters": {
                "cust_brandCompanyJobSearch": ["SwissSign", "SwissSign AG", "SwissSign Group AG"]
            },
            "alertId": "",
            "rcmCandidateId": "",
            "pageNumber": 0,
        }
        seen = set()
        while True:
            data = (
                client.post(
                    "https://job.post.ch/services/recruiting/v1/jobs",
                    headers={"X-CSRF-Token": token[1], "Accept": "application/json"},
                    json=query,
                )
                .raise_for_status()
                .json()
            )
            total = data["totalJobs"]
            if not total:
                break
            before = len(seen)
            for item in data["jobSearchResult"]:
                job = item["response"]
                key = str(job["id"])
                seen.add(key)
                if not any(
                    "swisssign" in brand.casefold()
                    for brand in job.get("cust_brandCompanyJobSearch", [])
                ):
                    raise ValueError("Swiss Post ignored the employer filter")
                place = ", ".join(x.split("|")[0] for x in job["jobLocationShort"])
                slug = job["unifiedUrlTitle"]
                link = f"https://job.post.ch/{job['brandUrl']}/job/{slug}/{key}-{locale}"
                records.setdefault(
                    key, Vacancy(job["unifiedStandardTitle"], link, place, "", external_id=key)
                )
            if len(seen) == total:
                break
            query["pageNumber"] += 1
            if len(seen) <= before or len(seen) > total:
                raise ValueError("Swiss Post returned incomplete results")

    def detail(row, doc):
        text = "\n".join(
            _content(el)
            for el in doc.cssselect(
                '[itemprop="description"], #unifyJobFooter .joblayouttoken, .jobDisplay .joblayouttoken'
            )
        )
        if len(text) < 100:
            raise ValueError("Missing SwissSign description")
        return replace(row, description=text)

    return swiss._details(client, list(records.values()), detail)


def _bucher(source: Source, client: ScraplingClient) -> list[Vacancy]:
    # The holding company delegates recruitment to its individual divisions.
    data = []
    unipektin = "https://www.bucherunipektin.com/de/offene-stellen"
    municipal = "https://www.buchermunicipal.com/ch/de/karriere/stellenangebote?work_area=All&country=All&job_type=All"
    landtechnik = "https://www.bucherlandtechnik.ch/unternehmen/offene-stellen"
    doc = _doc(client.get(unipektin))
    ads = doc.cssselect("tr[data-href]")
    if not ads:
        raise ValueError("Missing Bucher Unipektin vacancies")
    for row in ads:
        title, town, country = (pages._text(el) for el in row.cssselect("td"))
        path = row.get("data-href")
        if country == "Schweiz" and path.startswith("/de/"):
            data.append(
                Vacancy(title, urljoin(unipektin, path), town, "", company="Bucher Unipektin AG")
            )
    doc = _doc(client.get(landtechnik))
    links = set(
        doc.xpath(
            '//a[starts-with(@href,"https://www.bucherlandtechnik.ch/unternehmen/offene-stellen/")]/@href'
        )
    )
    if not links:
        raise ValueError("Missing Bucher Landtechnik vacancies")
    for link in sorted(links):
        data.append(Vacancy("", link, "Schweiz", "", company="Bucher Landtechnik AG"))
    doc = _doc(client.get(municipal))
    cards = doc.cssselect(".job-item")
    if not cards:
        raise ValueError("Missing Bucher Municipal vacancies")
    for card in cards:
        if "Schweiz" in pages._text(card):
            path = card.xpath('.//a[starts-with(@href,"/ch/de/jobs/")]/@href')[0]
            data.append(
                Vacancy("", urljoin(municipal, path), "Schweiz", "", company="Bucher Municipal AG")
            )

    def detail(row, doc):
        block = doc.cssselect("article.node, .buc-content-default, .text-module")[0]
        text = _content(block)
        title = row.title or pages._first(block, "h1")
        if not title or len(text) < 120:
            raise ValueError("Missing Bucher division job description")
        town = row.location
        if town == "Schweiz" and "Niederweningen" in text:
            town = "Niederweningen"
        return replace(row, title=title, description=text, location=town)

    return swiss._details(client, data, detail)


def _spitch(source: Source, client: ScraplingClient) -> list[Vacancy]:
    doc = _doc(client.get(source.url))
    cards = doc.cssselect(".job_box")
    if not cards:
        raise ValueError("Missing Spitch openings")
    jobs = []
    for card in cards:
        anchor = card.cssselect(".job_title a[href]")[0]
        link = urljoin(source.url, anchor.get("href"))
        if not link.startswith("https://spitch.ai/wp-content/uploads/"):
            raise ValueError("Missing Spitch vacancy attachment")
        if "/Vacancy_US_" in link and " in the US" in pages._text(card):
            continue
        job = pages._detail(client, link, {"use_label": True}, pages._text(anchor), "")
        text = job.description
        if re.search(r"\b(?:Based in (?:Germany|Milan)|Milan \(hybrid\))", text, re.IGNORECASE):
            continue
        city = re.search(r"\b(Z[uü]rich|Zug|Winterthur|Switzerland|Schweiz)\b", text, re.IGNORECASE)
        if not city:
            raise ValueError("Spitch attachment does not indicate a Swiss job location")
        jobs.append(replace(job, location=city[1]))
    return jobs


def collect(source: Source, client: ScraplingClient) -> list[Vacancy]:
    return {
        "swisssign": _swisssign,
        "bucher": _bucher,
        "spitch": _spitch,
        "amberg": _amberg,
        "schulthess": _schulthess,
        "tocco": _tocco,
        "zollikerberg": _zollikerberg,
        "planzer": _solique,
        "ipw": _solique,
        "jobylon": _jobylon,
        "aeb": _aeb,
        "asparagus": _monitor,
        "init7": _monitor,
        "upcircle": _monitor,
    }[source.options["platform"]](source, client)
