from __future__ import annotations

from datetime import date

import pytest

from app.models.generation_workflow import DraftBundle
from app.models.resume import MasterResume
from app.services.ats.cover_letter import (
    letter_salutation,
    letter_subject,
    misattributed_employers,
)
from app.services.ats.job_target import (
    VacancyInput,
    extract_job_target_without_model,
    text_without_requirements,
)
from app.services.ats.planner import (
    SkillMatch,
    build_tailoring_plan,
    coverage_score,
    plan_headline,
)
from app.services.ats.profile_index import (
    build_profile_index,
    parse_profile_date,
    split_statement_texts,
)
from app.services.ats.skill_dictionary import default_skill_dictionary
from app.services.ats.tailoring import (
    ModelResponse,
    TailoringError,
    TailoringSession,
    VacancyContext,
    resume_coverage,
)
from app.services.ats.wording import (
    check_free_text,
    check_statement,
    degree_subject,
    education_facts,
    evaluate_summary,
    headline_role,
    number_tokens,
    short_emphasis,
    stated_years,
    swiss_spelling,
    uses_swiss_spelling,
)
from app.services.education_text import degree_text
from app.services.generation_grounding import validate_grounded_bundle
from tests.tailoring_fixtures import VACANCY_TEXT, master_resume, master_resume_payload

TODAY = date(2026, 11, 1)
TITLE = "Backend Engineer (Python) 80-100%"


def _target():
    return extract_job_target_without_model(VacancyInput(title=TITLE, description=VACANCY_TEXT))


def _vacancy() -> VacancyContext:
    return VacancyContext(
        job_id="job-1",
        title=TITLE,
        company="Northwind Analytics AG",
        location="Zurich",
        text=VACANCY_TEXT,
    )


def _session(document_types=("tailored_resume",), **overrides) -> TailoringSession:
    return TailoringSession(
        **{
            "master": master_resume(),
            "target": _target(),
            "vacancy": _vacancy(),
            "document_types": document_types,
            "today": TODAY,
            **overrides,
        }
    )


def _echo_structure(session: TailoringSession, changes=None) -> ModelResponse:
    """A translation that returns every label unchanged unless `changes` replaces it."""
    changes = changes or {}
    source = session._structure_source()

    def item(entry):
        return {"id": entry["id"], "text": changes.get(entry["id"], entry["text"])}

    return ModelResponse(
        data={
            "role_titles": [item(entry) for entry in source["role_titles"]],
            "education": [
                {
                    "id": entry["id"],
                    "credential": changes.get(f"{entry['id']}.credential", entry["credential"]),
                    "field_of_study": changes.get(
                        f"{entry['id']}.field_of_study", entry["field_of_study"]
                    ),
                    "details": [item(detail) for detail in entry["details"]],
                }
                for entry in source["education"]
            ],
            "skill_categories": [item(entry) for entry in source["skill_categories"]],
            "sections": [
                {
                    "id": entry["id"],
                    "title": entry["title"],
                    "items": [item(value) for value in entry["items"]],
                }
                for entry in source["sections"]
            ],
        }
    )


def _answer(session: TailoringSession, requests, *, structure=None, **wording):
    """Responses for one round: wording echoes, structure translations unchanged."""
    return [
        _echo_structure(session, structure)
        if request.kind == "structure"
        else _echo_wording(session, request, **wording)
        for request in requests
    ]


def _echo_wording(session: TailoringSession, request, *, changes=None, summary=""):
    """A model that returns each statement unchanged unless `changes` rewrites it."""
    changes = changes or {}
    statements = {item.statement.id: item.statement.text for item in session.plan.statements}
    return ModelResponse(
        data={
            "summary": summary,
            "statements": [
                {"id": item, "text": changes.get(item, statements[item]), "emphasis": []}
                for item in request.statement_ids
            ],
        }
    )


# --- Profile index ------------------------------------------------------------


def test_profile_dates_are_parsed_at_month_precision() -> None:
    assert parse_profile_date("06/2025") == date(2025, 6, 1)
    assert parse_profile_date("2024", end=True) == date(2024, 12, 1)
    assert parse_profile_date("März 2023") == date(2023, 3, 1)
    assert parse_profile_date("soon") is None


def test_a_bullet_holding_a_list_is_split_into_statements() -> None:
    assert split_statement_texts("- Built the API\n- Wrote the tests") == [
        "Built the API",
        "Wrote the tests",
    ]
    assert split_statement_texts("One plain statement.") == ["One plain statement."]


def test_skill_depth_counts_role_months_and_ignores_skills_only_listed() -> None:
    index = build_profile_index(master_resume(), today=TODAY)

    # Python is in the stack of both roles: 09/2024-05/2025 and 06/2025-11/2026.
    assert index.skills["python"].months == 27
    assert index.skills["python"].last_used == date(2026, 11, 1)
    assert index.skills["kubernetes"].experience_ids == ("role-atlas",)
    # TypeScript is listed under Skills but was never used in a role.
    assert index.skills["typescript"].months == 0
    assert index.skills["typescript"].in_skills_section
    assert index.total_months == 27


# --- Planner ------------------------------------------------------------------


def test_plan_keeps_every_statement_and_drops_unrelated_ones_first() -> None:
    master = master_resume()
    plan = build_tailoring_plan(master, build_profile_index(master, today=TODAY), _target())

    assert [item.experience_id for item in plan.experiences] == ["role-atlas", "role-borealis"]
    # Statements are ordered by their value for the vacancy inside each role.
    assert [item.statement.id for item in plan.experiences[0].statements] == [
        "role-atlas-bullet-1",
        "role-atlas-bullet-2",
        "role-atlas-bullet-3",
        "role-atlas-bullet-4",
    ]
    assert plan.excluded_statement_ids == ()
    # Under page pressure the statements without a link to the vacancy go first.
    assert set(plan.drop_order[:3]) == {
        "role-borealis-bullet-3",
        "role-borealis-bullet-2",
        "role-atlas-bullet-4",
    }
    # The best statement of each role is never dropped for page fitting.
    assert "role-atlas-bullet-1" not in plan.drop_order
    assert "role-borealis-bullet-1" not in plan.drop_order


def test_a_role_with_many_statements_keeps_its_most_valuable_ones() -> None:
    master = master_resume(extra_bullets_per_role=8)
    plan = build_tailoring_plan(master, build_profile_index(master, today=TODAY), _target())

    assert [len(item.statements) for item in plan.experiences] == [8, 8]
    assert len(plan.excluded_statement_ids) == 4 + 3
    assert "role-atlas-bullet-1" in {item.statement.id for item in plan.statements}


def test_plan_reports_gaps_only_for_skills_the_profile_lacks() -> None:
    master = master_resume()
    plan = build_tailoring_plan(master, build_profile_index(master, today=TODAY), _target())
    support = {match.label: match.support for match in plan.matches}

    assert support["FastAPI"] == "experience"
    assert support["AWS"] == "profile"
    assert support["Terraform"] == "gap"
    assert "Kafka" not in {match.label for match in plan.gaps}  # preferred, not required


def test_headline_adopts_the_vacancy_title_without_unearned_seniority() -> None:
    master = master_resume()
    index = build_profile_index(master, today=TODAY)
    target = extract_job_target_without_model(
        VacancyInput(title="Senior Backend Engineer", description=VACANCY_TEXT)
    )
    plan = build_tailoring_plan(master, index, target)

    assert plan.headline == "Backend Engineer | Python, FastAPI, PostgreSQL"
    assert plan_headline(master, target, ()) == "Backend Engineer"
    # Workload and bracketed additions of the posting title never reach the headline.
    assert plan_headline(master, _target(), ()) == "Backend Engineer"


def test_coverage_prefers_experience_over_the_skills_list() -> None:
    target = _target()
    in_experience = coverage_score(
        target, experience_text="Built services with FastAPI and PostgreSQL.", skills_text=""
    )
    in_skills = coverage_score(target, experience_text="", skills_text="FastAPI, PostgreSQL")

    assert in_experience.score > in_skills.score > 0


# --- Fact guard ---------------------------------------------------------------

SOURCE = "Cut report generation time by 40% by rebuilding the export service in Python."


@pytest.mark.parametrize(
    ("text", "issue"),
    [
        ("Cut report generation time by 60% by rebuilding the export service in Python.", "number"),
        ("Cut report generation time by 40% by rebuilding the export service in Go and Kafka.",
         "technolog"),
        ("Cut report generation time by 40% for 12 teams with the AcmeFlow platform.", "new"),
        ("Cut report generation time by 40% at Borealis Shop AG.", "employer"),
    ],
)
def test_guard_rejects_facts_that_the_source_does_not_contain(text: str, issue: str) -> None:
    result = check_statement(
        text,
        source=SOURCE,
        other_employers=["Borealis Shop AG"],
        dictionary=default_skill_dictionary(),
    )

    assert not result.ok
    assert any(issue in item for item in result.issues)


def test_guard_accepts_a_rephrasing_and_a_planned_vacancy_term() -> None:
    dictionary = default_skill_dictionary()
    assert check_statement(
        "Rebuilt the export service in Python, cutting report generation time by 40%.",
        source=SOURCE,
        dictionary=dictionary,
    ).ok
    assert check_statement(
        "Built Postgres-backed reporting.",
        source="Built PostgreSQL-backed reporting.",
        terms=["Postgres"],
        dictionary=dictionary,
    ).ok
    assert number_tokens("5'000 and 5,000 and 5000") == {"5000"}


PLAIN_SOURCE = "Built a reporting service for internal teams."


@pytest.mark.parametrize(
    ("text", "issue"),
    [
        ("Led a team of engineers building a reporting service.", "leadership"),
        ("Built a reporting service, cutting costs in half.", "magnitude"),
        ("Built a company-wide reporting service for all departments.", "scope"),
        ("Built a reporting service that improved visibility for internal teams.", "outcome"),
        ("Built a reporting service for Google and Siemens.", "new names: Google, Siemens"),
    ],
)
def test_guard_rejects_claims_and_clients_the_statement_does_not_make(
    text: str, issue: str
) -> None:
    result = check_statement(
        text, source=PLAIN_SOURCE, dictionary=default_skill_dictionary(), language="en"
    )

    assert any(issue in item for item in result.issues), result.issues


def test_guard_keeps_claims_the_statement_makes_in_any_language() -> None:
    dictionary = default_skill_dictionary()
    source = "Mentored two junior developers and cut release time by 30%."
    assert check_statement(
        "Cut release time by 30% and mentored two junior developers.",
        source=source,
        dictionary=dictionary,
        language="en",
    ).ok
    assert check_statement(
        "Betreute zwei Junior-Entwickler als Mentor und verkürzte die Release-Zeit um 30%.",
        source=source,
        dictionary=dictionary,
        language="de",
        translated=True,
    ).ok
    # Role facts may make a statement more specific but never lend it a claim.
    assert not check_statement(
        "Led the reporting service for internal teams.",
        source=PLAIN_SOURCE,
        role_facts=["Led the data team of five engineers."],
        dictionary=dictionary,
        language="en",
    ).ok
    # German capitalizes nouns: no name check there.
    assert check_statement(
        "Entwickelte einen Reporting-Service für interne Teams.",
        source=PLAIN_SOURCE,
        dictionary=dictionary,
        language="de",
        translated=True,
    ).ok


def test_letter_may_name_the_company_but_not_adopt_the_posting_requirements() -> None:
    posting = (
        "Über uns\nKestrel Bank runs the Falcon trading platform.\n"
        "Anforderungen\n- Experience with Murex and IFRS reporting\n"
        "Aufgaben\n- Operate our trading services"
    )
    names = text_without_requirements(posting)
    assert "Murex" not in names
    assert "Falcon" in names

    def check(text: str):
        return check_free_text(
            text,
            allowed_context="Backend engineer, Python",
            allowed_skill_ids=[],
            dictionary=default_skill_dictionary(),
            max_chars=900,
            names_context=names,
            language="en",
        )

    assert check("I would enjoy operating the Falcon platform at Kestrel Bank.").ok
    rejected = check("I bring hands-on experience with Murex and IFRS reporting.")
    assert any("Murex" in issue for issue in rejected.issues)


def test_letter_names_need_a_posting_with_a_requirements_section() -> None:
    without_headings = (
        "Kestrel Bank runs the Falcon trading platform. You bring experience with Murex."
    )
    assert text_without_requirements(without_headings) == ""

    # The layout `build_full_vacancy_description` produces for stored vacancies.
    generated = (
        "Description\nKestrel Bank is hiring.\n\nResponsibilities\n- Operate Falcon\n\n"
        "Requirements\n- Experience with Murex\n\nSkills\n- Calypso\n\n"
        "Company\nKestrel Bank builds the Osprey payment network."
    )
    names = text_without_requirements(generated)
    assert "Falcon" in names
    assert "Osprey" in names
    assert "Murex" not in names
    assert "Calypso" not in names


@pytest.mark.parametrize(
    ("location", "text", "swiss"),
    [
        ("Zürich", "Wir suchen eine Entwicklerin.", True),
        ("8001 Zurich, CH", "", True),
        ("", "Arbeitsort: Basel. Lohn in CHF.", True),
        ("Berlin", "Wir suchen eine Entwicklerin.", False),
        ("München", "Größe zählt nicht.", False),
    ],
)
def test_swiss_spelling_only_for_postings_in_switzerland(
    location: str, text: str, swiss: bool
) -> None:
    assert uses_swiss_spelling(text, location) is swiss
    expected = "Massnahmen" if swiss else "Maßnahmen"
    assert swiss_spelling("Maßnahmen", language="de", swiss=swiss) == expected


def test_german_posting_outside_switzerland_keeps_standard_spelling() -> None:
    berlin = VacancyContext(
        job_id="job-1",
        title=TITLE,
        company="Northwind Analytics GmbH",
        location="Berlin",
        text=VACANCY_TEXT.replace("Swiss ", "").replace("Zurich", "Berlin"),
    )
    session = _session(("tailored_resume", "cover_letter"), vacancy=berlin, language="German")
    prompts = [request.prompt for request in session.first_round()]

    assert all("standard German spelling" in prompt for prompt in prompts)
    assert not any("ss instead of ß" in prompt for prompt in prompts)
    assert "ss instead of ß" in _session(language="German").first_round()[0].prompt


# --- Session ------------------------------------------------------------------


def test_session_assembles_a_grounded_resume_from_accepted_wording() -> None:
    session = _session()
    requests = session.first_round()
    assert [request.kind for request in requests] == ["wording"]
    rewritten = "Rebuilt the export service in Python with FastAPI and PostgreSQL, cutting " \
        "report generation time by 40%."
    session.apply(
        requests,
        [
            _echo_wording(
                session,
                requests[0],
                changes={"role-atlas-bullet-1": rewritten},
                summary="Backend developer building Python services and data pipelines.",
            )
        ],
    )
    assert session.retry_round() == []
    result = session.finish()

    resume = result.resume
    assert resume is not None
    assert [item.master_experience_id for item in resume.experiences] == [
        "role-atlas",
        "role-borealis",
    ]
    assert resume.experiences[0].period == "06/2025 – Present"
    bullets = {bullet.id: bullet for item in resume.experiences for bullet in item.bullets}
    assert bullets["role-atlas-bullet-1"].text == rewritten
    assert bullets["role-atlas-bullet-1"].evidence_ids == ["profile:role-atlas-achievement-1"]
    assert resume.languages == session.master.languages
    assert {skill.name for skill in resume.skills} == {skill.name for skill in session.master.skills}
    # The same rules the previous pipeline enforced on model output still hold.
    validate_grounded_bundle(
        DraftBundle(resume=resume), master_resume=session.master, target_job_id="job-1"
    )
    assert result.report["statements"]["reworded"] == 1
    assert result.report["score"]["after"] >= result.report["score"]["before"]
    assert {"label": "Terraform", "importance": "preferred"} in result.report["gaps"]


INVENTED = {"role-atlas-bullet-2": "Processed 9 TB of retail data per month with Kafka."}
GERMAN_BULLET_2 = (
    "Verarbeitete 2 TB Retail-Daten pro Monat durch den Aufbau von Ingestion-Pipelines "
    "auf Kubernetes."
)


def _german_session_after_two_rejections() -> TailoringSession:
    session = _session(language="German")
    assert session.translated
    leader = "Led a company-wide team building Python services."
    requests = session.first_round()
    session.apply(requests, _answer(session, requests, changes=INVENTED, summary=leader))
    retry = session.retry_round()
    session.apply(retry, [_echo_wording(session, retry[0], changes=INVENTED, summary=leader)])
    return session


def test_translated_resume_translates_a_rejected_statement_and_the_summary() -> None:
    session = _german_session_after_two_rejections()
    translation = session.translation_round()
    assert [request.kind for request in translation] == ["translation"]
    assert translation[0].statement_ids == ("role-atlas-bullet-2",)
    assert translation[0].include_summary
    assert "You translate only" in translation[0].prompt
    session.apply(
        translation,
        [
            ModelResponse(
                data={
                    "summary": "Backend-Entwicklerin, die Python-Services und Datenpipelines "
                    "entwickelt.",
                    "statements": [
                        {"id": "role-atlas-bullet-2", "text": GERMAN_BULLET_2, "emphasis": []}
                    ],
                }
            )
        ],
    )
    result = session.finish()

    bullets = {bullet.id: bullet.text for item in result.resume.experiences for bullet in item.bullets}
    assert bullets["role-atlas-bullet-2"] == GERMAN_BULLET_2
    assert result.resume.summary is not None
    assert result.resume.summary.text.startswith("Backend-Entwicklerin")
    assert result.report["statements"]["untranslated"] == 0
    assert result.report["keptOriginal"] == []


def test_translated_resume_leaves_out_a_statement_without_a_valid_translation() -> None:
    session = _german_session_after_two_rejections()
    translation = session.translation_round()
    session.apply(
        translation, [_echo_wording(session, translation[0], changes=INVENTED, summary="")]
    )
    result = session.finish()

    bullets = {bullet.id for item in result.resume.experiences for bullet in item.bullets}
    assert "role-atlas-bullet-2" not in bullets
    assert result.report["statements"]["untranslated"] == 1
    assert result.report["untranslated"][0]["id"] == "role-atlas-bullet-2"
    assert any("left out" in warning for warning in result.warnings)
    validate_grounded_bundle(
        DraftBundle(resume=result.resume), master_resume=session.master, target_job_id="job-1"
    )


def test_resume_in_the_profile_language_needs_no_translation_round() -> None:
    session = _session()
    requests = session.first_round()
    session.apply(requests, [_echo_wording(session, requests[0], changes=INVENTED)])
    assert session.translation_round() == []


def test_translated_resume_translates_titles_and_education_but_not_names() -> None:
    payload = master_resume_payload()
    payload["skills"].append(
        {"id": "skill-ml", "name": "Model evaluation", "category": "Machine Learning",
         "evidenceIds": [payload["skills"][0]["evidenceIds"][0]]}
    )
    session = _session(master=MasterResume.model_validate(payload), language="German")
    requests = session.first_round()
    structure = next(request for request in requests if request.kind == "structure")
    assert "Atlas Data GmbH" not in structure.prompt
    assert "Example University of Applied Sciences" not in structure.prompt
    assert '"Languages"' not in structure.prompt  # core groups are labeled by templates

    session.apply(
        requests,
        _answer(
            session,
            requests,
            structure={
                "role-atlas": "Backend-Entwicklerin",
                # A number the title does not have: rejected, the profile title stays.
                "role-borealis": "Praktikantin Software Engineering 2024",
                "education-1.field_of_study": "Informatik",
                "education-detail-1": "Abschlussarbeit über Streaming-Datenpipelines.",
                "Machine Learning": "Maschinelles Lernen",
            },
        ),
    )
    result = session.finish()
    resume = result.resume

    roles = {item.master_experience_id: item for item in resume.experiences}
    assert roles["role-atlas"].title == "Backend-Entwicklerin"
    assert roles["role-atlas"].company == "Atlas Data GmbH"
    assert roles["role-borealis"].title == "Software Engineering Intern"
    education = resume.education[0]
    assert education.institution == "Example University of Applied Sciences"
    assert education.field_of_study == "Informatik"
    assert education.details[0].text == "Abschlussarbeit über Streaming-Datenpipelines."
    assert {skill.category for skill in resume.skills} >= {"Maschinelles Lernen", "Languages"}
    assert any("role-borealis" in issue for issue in result.report["translationIssues"])
    validate_grounded_bundle(
        DraftBundle(resume=resume), master_resume=session.master, target_job_id="job-1"
    )


def test_grounding_rejects_a_changed_title_in_the_profile_language() -> None:
    session = _session()
    requests = session.first_round()
    session.apply(requests, _answer(session, requests))
    resume = session.finish().resume
    payload = resume.model_dump(mode="json", by_alias=True)
    payload["experiences"][0]["title"] = "Head of Engineering"
    changed = type(resume).model_validate(payload)
    with pytest.raises(ValueError, match="title"):
        validate_grounded_bundle(
            DraftBundle(resume=changed), master_resume=session.master, target_job_id="job-1"
        )


def _postgres_session() -> TailoringSession:
    text = VACANCY_TEXT.replace("PostgreSQL", "Postgres")
    vacancy = VacancyContext(
        job_id="job-1", title=TITLE, company="Northwind Analytics AG", location="Zurich",
        text=text,
    )
    target = extract_job_target_without_model(VacancyInput(title=TITLE, description=text))
    return _session(target=target, vacancy=vacancy)


POSTGRES_BULLET = (
    "Cut report generation time by 40% by rebuilding the export service in Python with "
    "FastAPI and Postgres."
)


def test_report_names_a_vacancy_spelling_only_when_an_accepted_statement_uses_it() -> None:
    session = _postgres_session()
    invented = {"role-atlas-bullet-1": POSTGRES_BULLET.replace("40%", "60%")}
    requests = session.first_round()
    session.apply(requests, _answer(session, requests, changes=invented))
    retry = session.retry_round()
    session.apply(retry, _answer(session, retry, changes=invented))
    rejected = session.finish().report

    assert not any("own spelling" in change for change in rejected["changes"])

    session = _postgres_session()
    requests = session.first_round()
    session.apply(
        requests,
        _answer(session, requests, changes={"role-atlas-bullet-1": POSTGRES_BULLET}),
    )
    accepted = session.finish().report
    assert "Used the vacancy's own spelling for: Postgres." in accepted["changes"]
    assert accepted["score"]["after"] > accepted["score"]["before"]


def test_score_before_uses_the_statements_the_resume_shows() -> None:
    session = _german_session_after_two_rejections()
    translation = session.translation_round()
    session.apply(
        translation, [_echo_wording(session, translation[0], changes=INVENTED, summary="")]
    )
    result = session.finish()
    # The untranslated statement is not shown, so it does not count before either.
    shown = {bullet.id for item in result.resume.experiences for bullet in item.bullets}
    assert "role-atlas-bullet-2" not in shown
    unchanged = resume_coverage(
        session.target,
        bullets=[item.text for item in session.index.statements if item.id in shown],
        summary=session.master.summary.text,
        headline=session.master.basics.headline,
        skills=[skill.name for skill in result.resume.skills],
        dictionary=default_skill_dictionary(),
    )
    assert result.report["score"]["before"] == unchanged.score


def _master_with_concepts(names: list[str]) -> MasterResume:
    payload = master_resume_payload()
    for index, name in enumerate(names, start=1):
        evidence_id = f"source:concept-{index}"
        payload["evidence"].append({"id": evidence_id, "type": "source", "text": name})
        payload["skills"].append(
            {"id": f"concept-{index}", "name": name, "category": "", "evidenceIds": [evidence_id]}
        )
    return MasterResume.model_validate(payload)


def test_skills_list_concepts_only_when_the_vacancy_asks_and_the_resume_does_not_show_them(
) -> None:
    session = _session(
        master=_master_with_concepts(
            ["LLM", "Large Language Models", "Data Engineering", "JWT", "Microservices"]
        )
    )
    requests = session.first_round()
    session.apply(
        requests,
        [
            _echo_wording(
                session,
                requests[0],
                summary="Backend developer who builds Python services and data pipelines.",
            )
        ],
    )
    resume = session.finish().resume
    assert resume is not None

    names = [skill.name for skill in resume.skills]
    # Every technology stays; of the concepts only the vacancy's LLM requirement is
    # listed, once, because nothing else in the resume shows it. Data pipelines are
    # already in the summary; JWT and Microservices are not asked for.
    assert [skill.name for skill in resume.skills if skill.category] == [
        skill.name for skill in session.master.skills if skill.category
    ]
    assert [skill.name for skill in resume.skills if not skill.category] == ["LLM"]
    assert "Microservices" not in names
    validate_grounded_bundle(
        DraftBundle(resume=resume), master_resume=session.master, target_job_id="job-1"
    )


def test_rejected_statement_is_retried_once_and_then_keeps_the_profile_wording() -> None:
    session = _session()
    requests = session.first_round()
    invented = {"role-atlas-bullet-2": "Processed 9 TB of retail data per month with Kafka."}
    session.apply(requests, [_echo_wording(session, requests[0], changes=invented, summary="")])

    retry = session.retry_round()
    assert len(retry) == 1
    assert "role-atlas-bullet-2" in retry[0].statement_ids
    assert "previousAttemptRejectedBecause" in retry[0].prompt
    session.apply(retry, [_echo_wording(session, retry[0], changes=invented)])
    result = session.finish()

    bullets = {bullet.id: bullet.text for item in result.resume.experiences for bullet in item.bullets}
    assert bullets["role-atlas-bullet-2"].startswith("Processed 2 TB of retail data")
    assert result.report["keptOriginal"][0]["id"] == "role-atlas-bullet-2"
    assert result.warnings
    # Without an accepted model summary the profile's own summary stays.
    assert result.resume.summary.text == session.master.summary.text


def test_session_fails_only_when_no_wording_came_back_at_all() -> None:
    session = _session()
    requests = session.first_round()
    session.apply(requests, [ModelResponse(error="timeout")])
    retry = session.retry_round()
    session.apply(retry, [ModelResponse(error="timeout")])

    with pytest.raises(TailoringError) as failure:
        session.finish()
    assert failure.value.code == "wording_failed"
    assert failure.value.retryable


def test_german_vacancy_switches_the_document_language_and_period_label() -> None:
    target = extract_job_target_without_model(
        VacancyInput(
            title="Backend Entwickler Python",
            description=(
                "Wir suchen eine Person für die Entwicklung unserer Python Services mit "
                "FastAPI und PostgreSQL. Sie arbeiten mit Docker und Kubernetes und "
                "bringen Erfahrung in der Softwareentwicklung mit."
            ),
        )
    )
    session = TailoringSession(
        master=master_resume(),
        target=target,
        vacancy=_vacancy(),
        document_types=("tailored_resume",),
        today=TODAY,
    )
    requests = session.first_round()
    assert "Write in German" in requests[0].prompt
    session.apply(requests, _answer(session, requests))
    resume = session.finish().resume

    assert resume.language == "de"
    assert resume.experiences[0].period == "06/2025 – heute"
    validate_grounded_bundle(
        DraftBundle(resume=resume), master_resume=session.master, target_job_id="job-1"
    )


# --- Cover letter -------------------------------------------------------------


def _letter_response(paragraphs):
    return ModelResponse(data={"contact_name": "", "paragraphs": paragraphs})


def test_cover_letter_is_built_by_code_around_checked_paragraphs() -> None:
    session = _session(("tailored_resume", "cover_letter"))
    requests = session.first_round()
    assert [request.kind for request in requests] == ["wording", "cover_letter"]
    session.apply(
        requests,
        [
            _echo_wording(session, requests[0]),
            _letter_response(
                [
                    {"text": "Your Backend Engineer role at Northwind Analytics AG matches the "
                     "Python services I build today.", "statement_ids": []},
                    {"text": "At Atlas Data GmbH I cut report generation time by 40% by "
                     "rebuilding the export service in Python with FastAPI and PostgreSQL.",
                     "statement_ids": ["role-atlas-bullet-1"]},
                    {"text": "I would welcome a conversation about your data platform.",
                     "statement_ids": []},
                ]
            ),
        ],
    )
    result = session.finish()

    letter = result.cover_letter
    assert letter is not None
    assert letter.subject == "Application for Backend Engineer (Python)"
    assert letter.salutation == "Dear Hiring Team,"
    assert letter.recipient == "Northwind Analytics AG\nZurich"
    assert letter.signature == "Mira Keller"
    assert letter.paragraphs[1].evidence_ids == ("profile:role-atlas-achievement-1",)


def test_cover_letter_with_an_invented_claim_is_dropped_but_the_resume_is_delivered() -> None:
    session = _session(("tailored_resume", "cover_letter"))
    bad = _letter_response(
        [
            {"text": "I have led Terraform migrations for 50 teams.", "statement_ids": []},
            {"text": "I would welcome a conversation.", "statement_ids": []},
        ]
    )
    requests = session.first_round()
    session.apply(requests, [_echo_wording(session, requests[0]), bad])
    retry = session.retry_round()
    assert [request.label for request in retry] == ["wording-retry", "cover-letter-retry"] or [
        request.label for request in retry
    ] == ["cover-letter-retry"]
    session.apply(
        retry,
        [bad if request.kind == "cover_letter" else _echo_wording(session, request)
         for request in retry],
    )
    result = session.finish()

    assert result.resume is not None
    assert result.cover_letter is None
    assert result.report["coverLetterIssues"]
    assert any("cover letter" in warning for warning in result.warnings)


def test_cover_letter_may_not_claim_a_requirement_the_profile_lacks() -> None:
    vacancy = VacancyContext(
        job_id="job-1",
        title=TITLE,
        company="Northwind Analytics AG",
        location="Zurich",
        text=VACANCY_TEXT.replace("- Fluent English", "- Experience with Murex"),
    )
    session = _session(("tailored_resume", "cover_letter"), vacancy=vacancy)
    requests = session.first_round()
    session.apply(
        requests,
        [
            _echo_wording(session, requests[0]),
            _letter_response(
                [
                    {"text": "Your Backend Engineer role at Northwind Analytics AG matches "
                     "the Python services I build today.", "statement_ids": []},
                    {"text": "I also bring hands-on experience with Murex.",
                     "statement_ids": []},
                    {"text": "I would welcome a conversation about your data platform.",
                     "statement_ids": []},
                ]
            ),
        ],
    )

    assert any("Murex" in issue for issue in session.letter_issues.get(2, ())), (
        session.letter_issues
    )


def test_salutation_names_a_person_only_when_the_posting_does() -> None:
    posting = "Questions? Contact Anna Muster, Head of Engineering."
    assert letter_salutation("Anna Muster", vacancy_text=posting, language="de") == (
        "Guten Tag Anna Muster"
    )
    assert letter_salutation("John Doe", vacancy_text=posting, language="en") == "Dear Hiring Team,"
    assert letter_subject("  Data   Engineer ", "de") == "Bewerbung als Data Engineer"


def test_knockouts_are_checked_against_experience_and_language_levels() -> None:
    target = extract_job_target_without_model(
        VacancyInput(title=TITLE, description=VACANCY_TEXT)
    )
    session = _session()
    by_kind = {item["kind"]: item for item in session.report(None)["knockouts"]}

    assert target.knockouts
    assert by_kind["experience"]["met"] is True
    assert by_kind["experience"]["detail"] == "Profile: 2 years 3 months"


def test_profile_language_level_reads_cefr_and_wording() -> None:
    from app.services.ats.tailoring import profile_language_level

    master = master_resume()
    assert profile_language_level(master, "en") == "C1"
    assert profile_language_level(master, "de") == "B1"
    assert profile_language_level(master, "fr") is None


# --- Summary, headline and letter quality ---------------------------------------


def _student_master(*, end_date: str = "June 2027", order=None) -> MasterResume:
    payload = master_resume_payload()
    payload["education"][0]["credential"] = "B.S. in Software Engineering"
    payload["education"][0]["endDate"] = end_date
    if order is not None:
        payload["sectionOrder"] = order
    return MasterResume.model_validate(payload)


def test_degree_text_never_repeats_a_preposition_or_the_field() -> None:
    assert degree_text("B.S. in Software Engineering", "Computer Science") == (
        "B.S. in Software Engineering, Computer Science"
    )
    assert degree_text("BSc", "Computer Science") == "BSc in Computer Science"
    assert degree_text("MSc Computer Science", "computer science") == "MSc Computer Science"
    assert degree_text("", "Informatik") == "Informatik"
    assert degree_subject("B.S. in Software Engineering", "Computer Science") == (
        "Software Engineering"
    )
    assert degree_subject("BSc", "Computer Science") == "Computer Science"


def test_education_facts_mark_studies_in_progress() -> None:
    facts = education_facts(_student_master(), today=TODAY)
    assert facts == [
        {
            "degree": "B.S. in Software Engineering, Computer Science",
            "subject": "Software Engineering",
            "school": "Example University of Applied Sciences",
            "status": "studying, graduating in June 2027",
        }
    ]
    assert education_facts(_student_master(end_date="2025"), today=TODAY)[0]["status"] == (
        "completed 2025"
    )
    assert education_facts(_student_master(end_date="Present"), today=TODAY)[0]["status"] == (
        "studying"
    )


def test_summary_prompt_states_no_years_below_two_and_passes_the_studies() -> None:
    session = _session(master=_student_master(), today=date(2026, 3, 1))
    assert stated_years(session.index) is None
    prompt = session.first_round()[0].prompt
    assert '"yearsOfExperience": null' in prompt
    assert "studying, graduating in June 2027" in prompt
    assert "Never a bare list of skills" in prompt


def test_summary_may_name_the_degree_and_the_expected_graduation() -> None:
    session = _session(master=_student_master())
    summary, issues = evaluate_summary(
        "Software Engineering student (B.S., expected June 2027) who builds Python services "
        "with FastAPI and PostgreSQL.",
        master=session.master,
        index=session.index,
        plan=session.plan,
        dictionary=default_skill_dictionary(),
        vacancy_text=VACANCY_TEXT,
        today=TODAY,
    )
    assert issues == ()
    assert summary.startswith("Software Engineering student")


def test_headline_names_technologies_not_concepts_or_everyday_tools() -> None:
    def match(label: str, canonical_id: str | None) -> SkillMatch:
        return SkillMatch(
            key=label.casefold(),
            label=label,
            canonical_id=canonical_id,
            importance="required",
            support="experience",
            statement_ids=("role-atlas-bullet-1",),
            months=12,
        )

    matches = (
        match("Git", "git"),
        match("search", None),
        match("REST APIs", "rest_api"),
        match("Python", "python"),
        match("PostgreSQL", "postgresql"),
    )
    assert plan_headline(master_resume(), _target(), matches) == (
        "Backend Engineer | Python, PostgreSQL"
    )


def test_emphasis_keeps_at_most_two_short_phrases() -> None:
    text = (
        "Reduced triage time by 80% by developing a Python automation tool that used "
        "the VirusTotal REST APIs and JSON."
    )
    assert short_emphasis(
        text,
        ["80%", "developing a Python automation tool that used", "REST APIs", "JSON"],
    ) == ("80%", "REST APIs")


def test_resume_keeps_the_section_order_of_the_profile() -> None:
    order = ["summary", "experience", "skills", "education", "languages"]
    session = _session(master=_student_master(order=order))
    requests = session.first_round()
    session.apply(requests, [_echo_wording(session, requests[0])])
    resume = session.finish().resume
    assert resume is not None
    assert list(resume.section_order) == order


def test_openai_api_counts_as_large_language_model_experience() -> None:
    assert default_skill_dictionary().lookup("OpenAI API") == "llm"


_TWO_EMPLOYERS = {"role-atlas": "Atlas Data GmbH", "role-borealis": "Borealis Shop AG"}


def test_letter_flags_a_result_placed_after_another_employer() -> None:
    master = master_resume()
    index = build_profile_index(master, today=TODAY)
    atlas = index.statement("role-atlas-bullet-1")
    borealis = index.statement("role-borealis-bullet-1")
    assert atlas is not None and borealis is not None
    wrong = (
        "At Atlas Data GmbH I cut report generation time by 40%. I also served 10,000+ "
        "requests per day with a Django REST module."
    )
    assert misattributed_employers(wrong, [atlas, borealis], _TWO_EMPLOYERS) == [
        "a result from Borealis Shop AG appears next to Atlas Data GmbH"
    ]
    right = (
        "At Atlas Data GmbH I cut report generation time by 40%. At Borealis Shop AG I "
        "served 10,000+ requests per day with a Django REST module."
    )
    assert misattributed_employers(right, [atlas, borealis], _TWO_EMPLOYERS) == []
    # Citing a statement without using it, or naming no employer, is not an error.
    assert misattributed_employers(
        "At Atlas Data GmbH I cut report generation time by 40%.", [atlas, borealis],
        _TWO_EMPLOYERS,
    ) == []
    assert misattributed_employers(
        "I served 10,000+ requests per day.", [atlas, borealis], _TWO_EMPLOYERS
    ) == []


def test_cover_letter_with_a_misattributed_result_is_sent_back_for_a_retry() -> None:
    session = _session(("tailored_resume", "cover_letter"))
    requests = session.first_round()
    session.apply(
        requests,
        [
            _echo_wording(session, requests[0]),
            _letter_response(
                [
                    {"text": "Your Backend Engineer role at Northwind Analytics AG matches the "
                     "Python services I build today.", "statement_ids": []},
                    {"text": "At Atlas Data GmbH I cut report generation time by 40%. I also "
                     "served 10,000+ requests per day with a Django REST module.",
                     "statement_ids": ["role-atlas-bullet-1", "role-borealis-bullet-1"]},
                    {"text": "I would welcome a conversation about your data platform.",
                     "statement_ids": []},
                ]
            ),
        ],
    )
    assert session.letter is None
    assert any("wrong employer" in reason for reason in session.letter_issues[2])
    retry = [request for request in session.retry_round() if request.kind == "cover_letter"]
    assert retry and "wrong employer" in retry[0].prompt


def test_letter_prompt_passes_the_studies_and_the_vacancy_level() -> None:
    session = _session(("cover_letter",), master=_student_master())
    prompt = session.first_round()[0].prompt
    assert "studying, graduating in June 2027" in prompt
    assert '"level":' in prompt
    assert "Name the employer of every achievement" in prompt


def test_a_wrapped_line_inside_a_bullet_stays_one_statement() -> None:
    text = (
        "• Accelerated the preparation of investigative materials by 30% by analyzing "
        "1,000+ domains and IP\naddresses and identifying 30+ infrastructure clusters.\n"
        "• Reduced triage time by 80%.\n"
        "Standalone line one.\nStandalone line two."
    )
    assert split_statement_texts(text) == [
        (
            "Accelerated the preparation of investigative materials by 30% by analyzing "
            "1,000+ domains and IP addresses and identifying 30+ infrastructure clusters."
        ),
        "Reduced triage time by 80%.",
        "Standalone line one.",
        "Standalone line two.",
    ]


def test_summary_gets_the_role_without_the_headline_skills() -> None:
    assert headline_role("Backend Developer | Python, SQL") == "Backend Developer"
    session = _session(master=_student_master())
    assert "|" in session.plan.headline
    prompt = session.first_round()[0].prompt
    assert f'"currentRole": "{headline_role(session.plan.headline)}"' in prompt
    assert "Write exactly two sentences" in prompt


def test_summary_retry_tells_the_model_why_the_first_summary_failed() -> None:
    session = _session()
    requests = session.first_round()
    session.apply(
        requests,
        [_echo_wording(session, requests[0], summary="Data engineer skilled in Snowflake.")],
    )
    assert session.summary_issues
    retry = session.retry_round()
    assert retry and "Your previous summary was rejected because" in retry[0].prompt


def test_summary_retry_keeps_the_key_statements_as_context() -> None:
    session = _session()
    requests = session.first_round()
    session.apply(requests, [_echo_wording(session, requests[0], summary="Snowflake expert.")])
    retry = session.retry_round()
    assert retry and retry[0].statement_ids == ()
    assert '"keyStatements": [' in retry[0].prompt
    assert "Cut report generation time by 40%" in retry[0].prompt


def test_letter_knows_whether_the_latest_role_has_ended() -> None:
    payload = master_resume_payload()
    payload["experiences"][0]["isCurrent"] = False
    payload["experiences"][0]["endDate"] = "09/2026"
    session = _session(("cover_letter",), master=MasterResume.model_validate(payload))
    prompt = session.first_round()[0].prompt
    assert '"latestRoleIsCurrent": false' in prompt
    assert "currentRole" not in prompt
