"""Direct-company adapter for public recruitment boards and employer pages."""

import re
from importlib import import_module
from urllib.parse import urlsplit

import httpx

from app.core.vacancy_sources import DirectCompanyParserDefinition
from app.models.parsers import LinkedInSearchRequest, ParsedJob, ParserSearchResponse
from app.services.parsers.companies.base import DirectCompanyRequestError
from app.services.parsers.scrapling_client import ScraplingClient

from .common import Source, Vacancy, clean_text, swiss_location

_OPEN_APPLICATION = re.compile(
    r"\b(?:open applications?|general applications?|spontaneous applications?|"
    r"unsolicited applications?|spontanbewerbung(?:en)?|initiativbewerbung(?:en)?|"
    r"candidature spontanée|talent (?:pool|community))\b",
    re.IGNORECASE,
)


def _web_url(value: str | None) -> bool:
    if not value:
        return False
    parsed = urlsplit(value)
    return parsed.scheme in ("https", "http") and bool(parsed.hostname) and not parsed.username


def normalize(source: Source, items: list[Vacancy]) -> ParserSearchResponse:
    jobs: list[ParsedJob] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for item in items:
        title = " ".join((item.title or "").split())
        if not title or not _web_url(item.url):
            warnings.append("Omitted a posting with no usable title or public job URL")
            continue
        if _OPEN_APPLICATION.search(title) or (
            source.options.get("exclude_title")
            and re.search(source.options["exclude_title"], title, re.IGNORECASE)
        ):
            continue
        if source.kind == "feeds" and not swiss_location(item.location):
            continue
        if item.url in seen:
            continue
        seen.add(item.url)
        description = clean_text(item.description)
        raw = {"career_site": source.url}
        if item.external_id:
            raw["id"] = str(item.external_id)
        if item.detail_error or not description:
            raw["detail_error"] = item.detail_error or "Missing job description"
        jobs.append(
            ParsedJob(
                source=source.id,
                title=title,
                company=item.company or source.name,
                location=item.location or None,
                url=item.url,
                apply_url=item.apply_url if _web_url(item.apply_url) else item.url,
                description=description or None,
                raw=raw,
                posted_at=item.posted_at,
                employment_type=item.employment_type,
            )
        )
    return ParserSearchResponse(
        parser=source.id,
        status="completed",
        search_url=source.url,
        jobs=jobs,
        warnings=warnings,
        message=f"Collected {len(jobs)} openings at {source.name}",
    )


class CareerSiteParser:
    """Read the full configured scope before Rufina applies user filters."""

    def __init__(
        self,
        *,
        definition: DirectCompanyParserDefinition,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.parser_id = definition.id
        self.base_url = definition.careers_url
        self.transport = transport
        self.timeout_seconds = timeout_seconds
        reader = definition.reader
        if reader not in {
            "feeds",
            "enterprise",
            "swiss",
            "pages",
            "extra",
            "boards",
            "recover_swiss",
            "recover_feeds",
            "recover_enterprise",
        }:
            raise ValueError(f"Unsupported career site reader for {definition.id}")
        self.source = Source(
            definition.id,
            definition.name,
            definition.careers_url,
            reader,
            definition.options or {},
        )
        self.collect = import_module(f"{__name__}.{reader}").collect

    def search(self, request: LinkedInSearchRequest) -> ParserSearchResponse:
        try:
            with ScraplingClient(
                scrapling_defaults=self.source.options.get("scrapling_defaults", False),
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; Rufina/1.0; public vacancies)",
                    "Accept-Language": "de-CH,de;q=0.9,en;q=0.8",
                },
                timeout=self.timeout_seconds,
                follow_redirects=True,
                transport=self.transport,
            ) as client:
                items = self.collect(self.source, client)
            return normalize(self.source, items)
        except DirectCompanyRequestError:
            raise
        except Exception as exc:
            raise DirectCompanyRequestError(
                f"Could not read {self.source.name} vacancies: {str(exc)[:250]}"
            ) from exc
