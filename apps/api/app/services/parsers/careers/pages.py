"""Read employer-hosted job lists, detail pages and single-page vacancy cards."""

import io
import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx
from lxml import etree, html
from pypdf import PdfReader

from .common import Source, Vacancy, clean_text, document, swiss_location

Options = dict[str, Any]


def _text(node: html.HtmlElement) -> str:
    return " ".join(" ".join(node.itertext()).replace("\xad", "").split())


def _first(node: html.HtmlElement, selector: str) -> str:
    return next((_text(t) for t in node.cssselect(selector) if _text(t)), "")


def _fetch_page(client: httpx.Client, url: str, opts: Options) -> httpx.Response:
    if opts.get("dynamic"):
        return client.dynamic(url, wait=900, disable_resources=True)
    return client.get(url)


def _page(response: httpx.Response) -> html.HtmlElement:
    page = document(response)
    for child in page.cssselect("style, noscript, svg, template, iframe"):
        child.drop_tree()
    return page


def _body(node: html.HtmlElement, selector: str = "main") -> str:
    for el in node.cssselect("script, footer, nav, form, [hidden], [role='navigation']"):
        el.drop_tree()
    blocks = node.cssselect(selector) or node.cssselect("body") or [node]
    return "\n".join(clean_text(html.tostring(el, encoding="unicode")) for el in blocks)


def _apply(node: html.HtmlElement, url: str) -> str:
    for a in node.cssselect("a[href]"):
        if re.fullmatch(
            r"(?:jetzt\s+)?(?:online\s+)?(?:bewerben|bewerbung starten|apply(?: now)?|"
            r"bewirb dich(?: jetzt)?|zur bewerbung|postuler)(?:\s*[!→↗])?",
            _text(a),
            re.IGNORECASE,
        ):
            target = urljoin(url, a.get("href"))
            if target.startswith("https://"):
                return target
    return url


def _schema(node: html.HtmlElement) -> dict[str, Any]:
    for script in node.cssselect('script[type="application/ld+json"]'):
        if "JobPosting" not in (script.text or ""):
            continue
        try:
            data = json.loads(script.text, strict=False)
        except ValueError:
            continue
        for obj in data if isinstance(data, list) else [data]:
            if isinstance(obj, dict) and obj.get("@type") == "JobPosting":
                return obj
    return {}


def _location(data: dict[str, Any]) -> str:
    places = data.get("jobLocation") or []
    locations: list[str] = []
    for place in places if isinstance(places, list) else [places]:
        if not isinstance(place, dict):
            continue
        address = place.get("address") or {}
        if isinstance(address, dict):
            town = address.get("addressLocality") or place.get("name")
            if isinstance(town, str) and town.strip():
                locations.append(town.strip())
    return " / ".join(dict.fromkeys(locations))


def _apple_data(page: html.HtmlElement) -> dict[str, Any]:
    # The job site renders its state as a JSON-encoded string. Never evaluate JS.
    script = next(t.text for t in page.xpath("//script[contains(.,'__staticRouterHydrationData')]"))
    encoded = script.split("JSON.parse(", 1)[1].lstrip()
    return json.loads(json.JSONDecoder().raw_decode(encoded)[0])["loaderData"]


def _apple_detail(page: html.HtmlElement, url: str) -> Vacancy:
    job = _apple_data(page)["jobDetails"]["jobsData"]
    description = "\n".join(
        job.get(key) or ""
        for key in (
            "jobSummary",
            "description",
            "minimumQualifications",
            "preferredQualifications",
        )
    )
    return Vacancy(
        job["postingTitle"],
        url,
        " / ".join(x["name"] for x in job["locations"]),
        description,
        external_id=job["jobNumber"],
        posted_at=job.get("postingDateMeta"),
    )


def _check_ad(content: str, url: str) -> None:
    """Never turn a banner, general invitation or policy PDF into a vacancy."""
    if not re.search(
        r"(?i)bewerb|bewirb|aufgaben|anforderungen|wir suchen|dein profil|ihr profil|"
        r"responsibilit|qualifications|apply (?:now|here|for)|requirements|"
        r"we are looking for|job description|your role|what you.ll do|"
        r"vos missions|postuler|candidature",
        content,
    ):
        raise ValueError(f"Unconfirmed vacancy content at {url}")


def _detail(
    client: httpx.Client,
    url: str,
    opts: Options,
    label: str,
    location: str,
) -> Vacancy:
    response = _fetch_page(client, url, opts).raise_for_status()
    if response.content.startswith(b"%PDF-"):
        pdf = PdfReader(io.BytesIO(response.content))
        content = "\n".join(p.extract_text() for p in pdf.pages)
        if opts.get("watch"):
            _check_ad(content, url)
        lines = [line.strip() for line in content.splitlines() if line.strip()]
        title = label if opts.get("use_label") else lines[opts.get("line", 0)]
        title = re.sub(r"\s*\(PDF.*$", "", title, flags=re.IGNORECASE)
        return Vacancy(title, url, location, content)
    if ".pdf" in urlsplit(url).path.lower():
        raise ValueError("Expected a vacancy PDF")
    page = _page(response)
    if opts.get("pages") == "apple":
        return _apple_detail(page, url)
    schema = _schema(page)
    title = label if opts.get("use_label") else _first(page, opts.get("title", "h1"))
    if not opts.get("title") and not opts.get("use_label"):
        title = schema.get("title") or title
    if opts.get("title_suffix"):
        title = re.sub(opts["title_suffix"], "", title)
    if opts.get("location_selector"):
        location = _first(page, opts["location_selector"]) or location
    else:
        location = _location(schema) or location
    if opts.get("location_pattern"):
        match = re.search(opts["location_pattern"], _text(page.cssselect("body")[0]))
        if match:
            location = match.group(1)
    apply_url = _apply(page, url)
    description = schema.get("description") or ""
    if opts.get("meta"):
        description = page.cssselect('meta[name="description"]')[0].get("content")
    elif len(clean_text(description)) < 900 or opts.get("body"):
        body = _body(page, opts.get("body", "main"))
        if len(body) > len(clean_text(description)):
            description = body
    if opts.get("watch") and not schema and apply_url == url:
        _check_ad(description, url)
    job_type = schema.get("employmentType")
    return Vacancy(
        clean_text(title),
        url,
        location,
        description,
        apply_url,
        posted_at=schema.get("datePosted"),
        employment_type=job_type if isinstance(job_type, str) else None,
    )


def _inline(page: html.HtmlElement, url: str, opts: Options) -> list[Vacancy]:
    items = []
    for card in page.cssselect(opts["cards"]):
        title = _first(card, opts["title"]) if opts.get("title") else _text(card)
        if not re.search(opts.get("label", "."), title, re.IGNORECASE):
            continue
        location = opts.get("location", "")
        if opts.get("location_selector"):
            location = _first(card, opts["location_selector"]) or location
        if opts.get("siblings"):
            lines = [title]
            for elem in card.itersiblings():
                if elem.tag == card.tag:
                    break
                lines.append(_text(elem))
            description = "\n".join(lines)
        else:
            description = _text(card)
        # Text fragments both deep-link into the ad and disambiguate shared URLs.
        job_url = url.split("#")[0] + "#:~:text=" + quote(title, safe="")
        if location:
            job_url += "&text=" + quote(location, safe="")
        items.append(Vacancy(title, job_url, location, description, _apply(card, job_url)))
    return items


def _links(page: html.HtmlElement, url: str, opts: Options) -> dict[str, tuple[str, str]]:
    links = {}
    hosts = {urlsplit(url).hostname, *opts.get("hosts", [])}
    for a in page.cssselect(opts.get("links", "a[href]")):
        href = a.get("href") or ""
        if not href and a.get("onclick"):
            match = re.search(r"""goToLink\(['"](https://[^'"]+)""", a.get("onclick"))
            href = match[1] if match else ""
        if opts.get("watch"):
            if not href or href.startswith(("#", "mailto:", "tel:")):
                continue
            link = urlsplit(urljoin(url, href))
            if (
                link.path.rstrip("/") == urlsplit(url).path.rstrip("/")
                and link.query == urlsplit(url).query
            ):
                continue
        if not href or not re.search(opts.get("match", "."), href, re.IGNORECASE):
            continue
        if re.search(r"spontanbewerbung|initiativbewerbung|talent[-_]?pool", href, re.IGNORECASE):
            continue
        if opts.get("exclude") and re.search(opts["exclude"], href, re.IGNORECASE):
            continue
        card = a
        for _ in range(opts.get("up", 0)):
            card = card.getparent()
        label = _first(card, opts["card_title"]) if opts.get("card_title") else _text(card)
        if not re.search(opts.get("label", ""), label, re.IGNORECASE):
            continue
        location = opts.get("location", "")
        if opts.get("card_location"):
            location = card.get(opts["card_location"]) or location
        if opts.get("card_place"):
            location = _first(card, opts["card_place"]) or location
        if opts.get("location_after"):
            location = label.rsplit(opts["location_after"], 1)[-1]
        if opts.get("local_cards") and not re.search(
            r"\b(?:Z[üu]rich|Switzerland|Schweiz|Swiss)\b", label, re.IGNORECASE
        ):
            continue
        absolute = urljoin(url, href)
        target = urlsplit(absolute)
        if target.scheme != "https" or target.hostname not in hosts or target.username:
            raise ValueError("Unrecognized employer job host")
        links.setdefault(absolute, (label, location))
    return links


def _checked(items: list[Vacancy], page: html.HtmlElement, opts: Options) -> list[Vacancy]:
    if not items:
        empty = opts.get("empty")
        for element in page.cssselect("script"):
            element.drop_tree()
        if not empty or not re.search(empty, _text(page), re.IGNORECASE):
            raise ValueError("No recognized job cards or confirmed empty state")
    for item in items:
        if (
            not re.search(r"[a-zA-ZÀ-ž]{2}", item.title)
            or len(item.title) > 280
            or len(clean_text(item.description)) < 100
        ):
            raise ValueError(f"Missing posting content at {item.url}")
    if opts.get("swiss_only"):
        return [v for v in items if swiss_location(v.location)]
    return items


def _sitemap(response: httpx.Response, options: Options) -> dict[str, tuple[str, str]]:
    root = etree.fromstring(
        response.raise_for_status().content,
        parser=etree.XMLParser(resolve_entities=False, no_network=True),
    )
    if etree.QName(root).localname != "urlset":
        raise ValueError("Expected a job sitemap")
    links = {}
    for node in root.findall("{*}url/{*}loc"):
        url = (node.text or "").strip()
        target = urlsplit(url)
        if re.search(options["match"], target.path):
            if target.hostname != response.url.host or target.scheme != "https":
                raise ValueError("Unexpected job host in sitemap")
            links[url] = ("", options.get("location", ""))
    if not links:
        raise ValueError("No matching job pages in sitemap")
    return links


def _structured_board(page: html.HtmlElement, url: str, opts: Options) -> list[Vacancy]:
    """Boards verified empty use their own empty message and Schema.org postings.

    If an employer switches to an unknown layout, the scan must fail instead
    of archiving the previous inventory or mistaking a careers banner for a job.
    """
    postings = []

    def visit(value: Any) -> None:
        if isinstance(value, list):
            for entry in value:
                visit(entry)
        elif isinstance(value, dict):
            if value.get("@type") == "JobPosting":
                postings.append(value)
            else:
                for child in value.values():
                    visit(child)

    for script in page.cssselect('script[type="application/ld+json"]'):
        if "JobPosting" in (script.text or ""):
            visit(json.loads(script.text, strict=False))
    jobs = []
    for item in postings:
        title = item["title"]
        link = item.get("url") or item.get("sameAs")
        if not link:
            link = "#:~:text=" + quote(title, safe="")
        jobs.append(
            Vacancy(
                title,
                urljoin(url, link),
                _location(item) or opts.get("location", ""),
                item["description"],
                posted_at=item.get("datePosted"),
            )
        )
    if len({job.url for job in jobs}) != len(jobs):
        raise ValueError("Repeated links in structured vacancy data")
    return _checked(jobs, page, opts)


def collect(source: Source, client: httpx.Client) -> list[Vacancy]:
    opts = source.options
    response = _fetch_page(client, opts.get("listing", source.url), opts)
    url = str(response.url)
    if opts.get("sitemap"):
        links = _sitemap(response, opts)
        page = html.fromstring("<html/>")
    else:
        page = _page(response)
        # Structured postings take priority over an invitation to send a CV.
        if opts.get("structured") or (
            opts.get("watch")
            and any(
                "JobPosting" in (entry.text or "")
                for entry in page.cssselect('script[type="application/ld+json"]')
            )
        ):
            return _structured_board(page, url, opts)
        if opts.get("cards"):
            return _checked(_inline(page, url, opts), page, opts)
        links = _links(page, url, opts)
    expected = None
    if opts.get("pages") == "apple":
        expected = int(_apple_data(page)["search"]["totalRecords"])
        for index in range(2, (expected + 19) // 20 + 1):
            extra = client.get(httpx.URL(url).copy_set_param("page", str(index)))
            links.update(_links(_page(extra), str(extra.url), opts))
    elif opts.get("pages") == "talentbrew":
        section = page.get_element_by_id("search-results")
        expected = int(section.get("data-total-job-results"))
        pages = int(section.get("data-total-pages"))
        if pages > 1:
            first = page.cssselect('.pagination a[href$="/1"]')[0].get("href")
            for index in range(2, pages + 1):
                extra = client.get(urljoin(url, first[:-1] + str(index)))
                links.update(_links(_page(extra), str(extra.url), opts))
    if expected is not None and len(links) != expected:
        raise ValueError(f"Found {len(links)} of {expected} unique job links")
    if not links and expected == 0:
        return []

    def read(link: str) -> Vacancy:
        return _detail(client, link, opts, *links[link])

    with ThreadPoolExecutor(max_workers=4) as pool:
        items = list(pool.map(read, links))
    return _checked(items, page, opts)
