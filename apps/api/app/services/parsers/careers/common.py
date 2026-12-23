"""Data shared by the employer catalog readers."""

import html
import re
from dataclasses import dataclass
from typing import Any

import httpx
from lxml import html as markup
from scrapling import Selector

from app.services.swiss_locations import resolve_swiss_cantons


def document(response: httpx.Response) -> markup.HtmlElement:
    """Use the DOM that Scrapling already parsed, retaining XPath support.

    HTTP fixtures and browser captures without an attached selector use the
    same Scrapling parser. Only this adapter depends on its backing lxml tree.
    """
    response.raise_for_status()
    selector = getattr(response, "scrapling", None)
    if selector is None:
        selector = Selector(response.text, url=str(response.url))
    return selector._root


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    url: str
    kind: str
    options: dict[str, Any]


@dataclass(frozen=True)
class Vacancy:
    title: str
    url: str
    location: str
    description: str
    apply_url: str | None = None
    company: str | None = None
    external_id: str | None = None
    posted_at: str | None = None
    employment_type: str | None = None
    detail_error: str | None = None


def clean_text(value: str | None) -> str:
    """Preserve paragraph boundaries in HTML and plain text used for screening."""
    if not value:
        return ""
    text = html.unescape(value)
    if re.search(r"</?[a-zA-Z][^>]*>", text):
        doc = markup.fragment_fromstring(text, create_parent="div")
        for elem in doc.xpath(".//script|.//style|.//noscript"):
            elem.drop_tree()
        for elem in doc.xpath(".//br|.//li|.//p|.//div|.//h1|.//h2|.//h3|.//h4|.//tr"):
            elem.tail = "\n" + (elem.tail or "")
        text = doc.text_content()
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def swiss_location(location: str) -> bool:
    """Recognize an explicit Swiss country or a Swiss place among several offices."""
    if not location:
        return False
    if re.search(r"\b(?:Switzerland|Schweiz|Suisse|Svizzera|Svizra)\b", location, re.IGNORECASE):
        return True
    # Some global boards use CH for China and have US and Swiss namesakes.
    location = re.sub(
        r"\b(?:CH - Shanghai,? China|(?:US - )?Bellevue,? (?:Washington|WA|United States)|Lake Zurich)\b",
        "",
        location,
        flags=re.IGNORECASE,
    )
    if re.search(r"\b(?:CH|CHE|Swiss)\b", location, re.IGNORECASE):
        return True
    if re.search(
        r"\b(?:Z(?:ü|ue|u)rich|Zurigo|Winterthur|Glattbrugg|Opfikon)\b", location, re.IGNORECASE
    ):
        return True
    parts = re.split(r"[;,|/\n()]|\s+(?:and|or|und|oder|&|[-–—])\s+", location)
    return any(len(part.strip()) > 2 and resolve_swiss_cantons(part.strip()) for part in parts)
