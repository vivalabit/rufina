"""Readable degree names shared by the summary, the cover letter and the renderers."""

from __future__ import annotations

import re

_PREPOSITION = re.compile(r"\s(?:in|im|en|of)\s", re.IGNORECASE)


def degree_text(credential: str, field_of_study: str) -> str:
    """Join a credential and its field without "BSc in X in Y" or a repeated field."""
    credential = " ".join(credential.split())
    field_of_study = " ".join(field_of_study.split())
    if not field_of_study or field_of_study.casefold() in credential.casefold():
        return credential
    if not credential:
        return field_of_study
    if _PREPOSITION.search(f" {credential} "):
        return f"{credential}, {field_of_study}"
    return f"{credential} in {field_of_study}"
