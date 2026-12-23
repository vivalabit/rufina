# Direct Company Parsers: Context and Implementation Guide

This document is the starting point for developing parsers for official company
career pages. It can be given to an AI in a new chat to quickly restore the
relevant architectural context.

## What Is a Direct Company?

A Direct Company is a vacancy source connected to an employer's official career
page without using Bright Data. When selected, its parser scans the entire
available company vacancy catalog. Common search fields and `results_limit` do
not currently restrict these scans: all vacancies are collected first, after
which the shared pipeline keeps only new vacancies and optionally filters them
with AI.

The current human-readable list of companies and career pages is stored in
[`docs/direct-companies.md`](direct-companies.md). The backend runtime source of
truth is `DIRECT_COMPANY_PARSERS` in
[`apps/api/app/core/vacancy_sources.py`](../apps/api/app/core/vacancy_sources.py).
The frontend catalog containing company names and logos is in
[`apps/web/src/lib/direct-company-catalog.ts`](../apps/web/src/lib/direct-company-catalog.ts).
These two catalogs and the documentation must remain synchronized when a source
is added.

## Zürich employer group

Use **Add Zürich group** under **Direct company pages** in either a manual
search or a schedule. This keeps earlier selections. Select **Information
Technology** and enable **Zürich (ZH)** in the canton filter to screen for
local IT roles. Leave specializations empty to include the full direction.
The group identifies employers with a local presence. A Swiss catalog may
cover other cantons, and a job without an unambiguous location remains
available for screening.

The API loads the group's entries from `apps/api/app/data/career_sites.json`.
Each entry provides a stable source ID, display name, careers URL, reader and
public board settings. Keep credentials and applicant data out of these settings.
Readers in `app/services/parsers/careers` return vacancy records for the normal
search, inventory and application workflow. The web catalog marks sources without a verified Swiss opening at setup
as `watch` and uses local monograms.

On a site first seen without openings, a structured reader recognizes the
employer's empty message and checks for Schema.org JobPosting entries on each
scan. A change to unrecognized content raises a source error. Verify the first
live posting before relying on such a site for unattended discovery. A few
global boards expose Swiss listings only through their own search filters.
Some job descriptions use a configured office location when the source omits
the city. Check the linked vacancy for the actual working arrangement.

Run `python -m pytest tests/test_careers*.py` from `apps/api` to check the readers
and inventory contract. A live check should also inspect individual detail
pages, application links, board totals and the source's warnings. Dynamic boards such as Bechtle, DXC and PI-ASP use Scrapling with the
application's Chromium installation.

## Direct employer transport

All live employer traffic goes through Scrapling. Use `ScraplingClient` from
`app.services.parsers.scrapling_client` for static pages, pagination, public
read-only search requests and attachments. A single `FetcherSession` retains
employer cookies for each scan. Use `client.dynamic()` for JS widgets or
`DynamicSession` to capture a site's own browser responses across several pages.
Keep browser readiness checks and catalog counts explicit. Treat incomplete
boards as failures and preserve prior vacancies.

For HTML use the Scrapling response selector or `careers.common.document` for
the underlying DOM. Decode feeds and PDFs from the original response bytes.
The `scrapling_defaults` option enables the library's standard headers for
sites that require them. A monitored section may publish only an invitation
to send a CV. Recognize its specific baseline and check for JobPosting data
and links to genuine job descriptions. Never ingest the invitation as a job.



## Stack

- Python 3.12, FastAPI, and Pydantic on the backend;
- `scrapling` for employer network requests, browser rendering and HTML selectors
- `httpx` for URL encoding, request and response formats, and test fixtures
- SQLAlchemy and PostgreSQL for known vacancies, screening results, and matches;
- OpenAI API or Codex through OpenClaw for AI screening and AI matching;
- Next.js, React, and TypeScript for source selection and vacancy display;
- local SVG logos in `apps/web/public/company-logos/`;
- pytest for the backend and Vitest with Testing Library for the frontend.

## Data Flow

1. The user selects companies in the UI. Their IDs are sent as regular vacancy
   sources, for example `sources: ["swisscom", "galaxus"]`.
2. `create_vacancy_search_runner()` adds dynamically created Direct Company
   parsers to the LinkedIn, Indeed, and jobs.ch parsers.
3. `create_direct_company_parsers()` imports each class from its `parser_path`
   and passes values from `Settings` according to its `settings_map`.
4. Each parser returns a `ParserSearchResponse` containing `ParsedJob` records.
5. `VacancySearchRunner` merges the results and deduplicates them by canonical
   URL or `title + company + location`. A failure in one company is recorded in
   `source_errors` without discarding successful results from other sources.
6. Every deduplicated parser result is upserted into the owner-scoped
   `discovered_vacancies` inventory by stable job ID, canonical URL, or
   normalized `title + company + location`. This write is committed before AI
   screening, so missing consent, timeouts, and model failures do not lose a
   discovered vacancy.
7. `prepare_new_job_candidates()` compares inventory vacancies with
   `StoredJobRecord` entries by stable job ID, canonical URL, and identity.
   Active and dismissed user records are not processed further.
8. Direct Companies always receive a neutral parser request and scan their full
   catalog. Each search can select a broad Direction and several Specializations
   (for example, IT with Backend and Frontend). Empty specialization selection
   means all professions in that direction. `screening.targetRoles` stores the
   direction and `screening.targetSpecializations` stores the narrower choices;
   a vacancy must match the direction **and at least one** selected specialization.
   Both are applied after discovery using the title and primary responsibilities,
   including synonymous and multilingual job titles. A generic title such as
   Software Engineer is assessed using the description; incidental technology or
   collaboration mentions do not establish a specialization. These choices belong
   to the search config and are preserved in scheduled searches. Independently,
   the global Vacancy Filter supplies seniority, posting-age, canton, and technology
   criteria. Aggregator-specific query filters remain scoped to their source.
   Swiss cantons are resolved locally from canton names/codes, localities,
   municipalities, and postcodes using the bundled official swisstopo directory
   (`apps/api/app/data/swiss_localities.json`). Only confidently resolved locations
   outside all selected cantons are rejected; unknown, ambiguous, and remote
   locations pass this criterion. With several locations, any matching canton
   suffices. Other active criteria still apply. Refresh the snapshot with
   `scripts/update_swiss_localities.py` using its documented CSV ZIP import command.
   Explicit seniority mismatches found in structured seniority or the vacancy
   title are rejected deterministically before AI. Remaining candidates without
   a reusable decision are sent to AI in batches.
   Decisions are cached by vacancy hash, configuration hash, model, and prompt
   version. A cached `keep` can materialize a missing user record, while cached
   `reject` and `uncertain` decisions remain inventory-only. Screening errors
   are retried. External AI processing requires current user consent.
9. Only a `keep` decision creates a `StoredJobRecord`; `reject`, `uncertain`,
   and screening errors never enter the user-facing `/jobs` list.
10. Persisted new vacancies can additionally receive an AI match against the
   candidate profile when `aiAnalysisEnabled` is enabled. This is a separate
   stage that runs after screening.
11. A stored vacancy ID begins with `<source-id>-`. The frontend uses this prefix
   to find the company in its catalog and display the correct logo.

## Persistent Vacancy Inventory

The persistence layers have separate responsibilities:

- `discovered_vacancies` is the complete technical catalog of normalized
  vacancies observed by parsers, including rejected and uncertain results;
- `job_screening_decisions` is append-only screening audit and cache data for a
  specific vacancy/config/model/prompt identity;
- `stored_jobs` is the user-facing list used by applications, documents,
  matching, dismiss, and related workflows.

Changing screening-relevant vacancy content changes `vacancy_hash` and causes a
new decision. Changing the screening filter, model, or prompt version also
causes a new decision without deleting old audit history. A keep from one
configuration never makes a later ordinary search hide an active user record,
and a dismissed record always takes precedence.

Direct Company registry entries declare `full_catalog=True`. Parser-level
keywords, location, remote, seniority, job type, and posting-date values are
neutralized for these sources, and the shared post-parser date filter skips
them. This ensures every observed company vacancy reaches the inventory before
screening. After a successful `completed` scan, active inventory records from
that source that were not seen are marked `inactive` and receive
`unavailable_at`. A failed, timed-out, queued, running, or otherwise partial
scan must not mark vacancies unavailable.

Run statistics distinguish new, changed, and unchanged inventory observations
(`jobsDiscoveredNew`, `jobsDiscoveredUpdated`, `jobsAlreadyObserved`) and count
new external screening batches separately (`jobsScreeningAiCalls`).

The main orchestration code is located in:

- [`apps/api/app/services/vacancy_search.py`](../apps/api/app/services/vacancy_search.py);
- [`apps/api/app/services/job_search_execution.py`](../apps/api/app/services/job_search_execution.py);
- [`apps/api/app/services/parsers/companies/__init__.py`](../apps/api/app/services/parsers/companies/__init__.py).

## Parser Contract

Create each parser in `apps/api/app/services/parsers/companies/<id>.py`. Start
from an existing parser for the same ATS or integration type instead of copying
an unrelated company: Swisscom is the Workday JSON API example, Galaxus is the
HTML plus JSON-LD/detail-page example, and SBB discovers an internal JSON
endpoint from HTML.

The minimum class contract is:

```python
class ExampleJobsParser:
    parser_id = "example"

    def __init__(self, *, base_url: str, timeout_seconds: float, ...):
        ...

    def search(self, request: LinkedInSearchRequest) -> ParserSearchResponse:
        jobs = [...]  # Collect the complete catalog.
        return ParserSearchResponse(
            parser=self.parser_id,
            status="completed",
            search_url=self.base_url,
            jobs=jobs,
            message=f"Scanned {len(jobs)} Example vacancies",
        )
```

Normalize every vacancy into `ParsedJob` from
[`apps/api/app/models/parsers.py`](../apps/api/app/models/parsers.py). The most
important fields are:

- `source` — exactly the same ID as `parser_id` and the registry ID;
- `title`, `company`, and `location` — used for fallback deduplication;
- `url` — a stable public URL and the primary identity for a new vacancy;
- `apply_url` — the direct application link when different from `url`;
- `description` — complete cleaned text for effective AI screening and matching;
- `posted_at`, `employment_type`, `seniority`, and salary fields when available;
- `raw` — the original record, pagination metadata, and detail-fetch diagnostics.

Expected behavior:

- do not truncate the complete catalog using `request.results_limit`;
- follow all real pagination and add a defensive `max_pages` limit when the
  external API determines the page count;
- deduplicate records inside the source when `request.deduplicate=True`;
- use reasonable timeouts, browser-like headers, and redirect handling;
- load detail pages concurrently with a limited `detail_workers` value;
- preserve the listing record when an individual detail page fails, when it is
  safe to do so, and store `detail_error` in `raw`;
- raise a subclass of `DirectCompanyRequestError` when the listing API is
  broken, the payload is unexpected, or parsing cannot safely continue;
- do not add company-specific imports or conditionals to the central runner.

## Adding a New Company

1. Inspect the official site. Prefer JSON APIs and JSON-LD over parsing the
   visual DOM. Identify pagination, total count, stable job ID, detail URL, and
   application URL.
2. Add base URL, timeout, `max_pages`, and/or `detail_workers` settings to
   [`apps/api/app/core/settings.py`](../apps/api/app/core/settings.py).
3. Create `<id>.py` using the parser contract above. The ID must be stable and
   lowercase, for example `example_company`.
4. Register the parser in `DIRECT_COMPANY_PARSERS` with its `id`, display
   `name`, public `careers_url`, `module:Class` `parser_path`, and constructor
   argument to Settings field mappings in `settings_map`.
5. Add the same company to `directCompanyCatalog`. The IDs must match exactly.
6. Store a compact official SVG at
   `apps/web/public/company-logos/<id>.svg`. Configure `logoSrc`, accessible
   `logoAlt`, and correct intrinsic `logoWidth` and `logoHeight`. Prefer a square
   symbol without a long wordmark for vacancy-list icons.
7. Add the company to [`docs/direct-companies.md`](direct-companies.md).
8. Create `apps/api/tests/test_<id>_parser.py` and update frontend tests when
   necessary.

## Minimum Test Coverage

Backend tests for a new source should verify that:

- every page and listing record is collected even with a small `results_limit`;
- the API payload or HTML is correctly normalized into `ParsedJob`;
- detail pages enrich the description, location, dates, and application URL;
- an individual detail-page failure preserves the basic vacancy when safe;
- a malformed listing payload becomes `DirectCompanyRequestError`;
- `max_pages` prevents silent catalog truncation;
- the parser is created through the shared runner;
- a stored vacancy receives `logo == "company"`, the correct department, and an
  ID with the source prefix.

Frontend tests should verify that the company is available in the Direct
Companies selector and that a vacancy with ID `<id>-...` displays the expected
logo and alt text.

Useful commands from the repository root:

```bash
cd apps/api && python -m pytest --quiet tests/test_<id>_parser.py
cd apps/api && python -m ruff check app/services/parsers/companies/<id>.py tests/test_<id>_parser.py
pnpm --filter @rufina/web typecheck
pnpm --filter @rufina/web test
git diff --check
```

After implementation, run one live smoke test against the official site. Check
the number of listing records, normalized jobs, available descriptions and
application URLs, and verify that pagination terminates. A live test does not
replace deterministic tests using `httpx.MockTransport` or fake responses.

## Files Usually Changed

```text
apps/api/app/core/settings.py
apps/api/app/core/vacancy_sources.py
apps/api/app/services/parsers/companies/<id>.py
apps/api/tests/test_<id>_parser.py
apps/web/src/lib/direct-company-catalog.ts
apps/web/public/company-logos/<id>.svg
apps/web/src/app/page.test.tsx
docs/direct-companies.md
```

Do not modify dependency locks or constraints if the parser only uses the
existing `httpx` and `scrapling` dependencies. Do not duplicate AI filtering
inside a parser: its responsibility is to collect and normalize vacancies
completely and reliably. New-only detection, screening, persistence, and
matching belong to the shared pipeline.
