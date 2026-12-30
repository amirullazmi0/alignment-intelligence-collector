"""Whether two records are the same regulation, whatever source they came from.

Same rule as alignment-intelligence-nest ``src/documents/regulation-identity.ts``
(the backend rejects a second copy with 409); here it lets the JDIHN sweep skip a
regulation before downloading its PDF. Type, number and year must match, and:

- a national type is enough (its numbers are unique nationwide), or
- the title up to "tentang" must be the same and name the issuer. Permen and Perda
  numbers repeat across ministries and regions, so a title that only says
  "Peraturan Daerah Nomor 1 Tahun 2023" never matches anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

NATIONAL_TYPES = frozenset(
    {
        "undang-undang",
        "undang-undang darurat",
        "peraturan pemerintah pengganti undang-undang",
        "peraturan pemerintah",
        "peraturan presiden",
        "keputusan presiden",
        "instruksi presiden",
        "penetapan presiden",
        "ketetapan majelis permusyawaratan rakyat",
    }
)


@dataclass(frozen=True, slots=True)
class RegulationIdentity:
    title: str | None
    law_type: str | None
    law_number: str | None
    law_year: int | None


def _words(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.lower()).split())


def _strip_zeros(word: str) -> str:
    return re.sub(r"^0+(?=\d)", "", word)


#: Spellings of one type used by different sources.
TYPE_ALIASES = {
    "ketetapan mpr": "ketetapan majelis permusyawaratan rakyat",
    "tap mpr": "ketetapan majelis permusyawaratan rakyat",
    "perppu": "peraturan pemerintah pengganti undang-undang",
}


def normalized_type(law_type: str | None) -> str | None:
    if not law_type:
        return None
    value = " ".join(law_type.lower().split())
    return TYPE_ALIASES.get(value, value) or None


def normalized_number(law_number: str | None) -> str | None:
    if not law_number:
        return None
    value = _strip_zeros(re.sub(r"\s+", "", law_number.lower()))
    return value if value and value != "-" else None


def issuer_head(identity: RegulationIdentity) -> str | None:
    """Title up to "tentang", as words; None when it names nothing beyond type, number, year."""
    if not identity.title:
        return None
    before_subject = re.split(r"\btentang\b", identity.title, maxsplit=1, flags=re.I)[0]
    head_words = [_strip_zeros(word) for word in _words(before_subject).split()]
    law_type = normalized_type(identity.law_type)
    number = normalized_number(identity.law_number)
    if not head_words or not law_type or not number or identity.law_year is None:
        return None
    generic = {
        *_words(law_type).split(),
        *_words(number).split(),
        str(identity.law_year),
        "nomor",
        "no",
        "tahun",
    }
    if all(word in generic for word in head_words):
        return None
    return " ".join(head_words)


def same_regulation(a: RegulationIdentity, b: RegulationIdentity) -> bool:
    law_type = normalized_type(a.law_type)
    number = normalized_number(a.law_number)
    if not law_type or not number or a.law_year is None:
        return False
    if law_type != normalized_type(b.law_type):
        return False
    if number != normalized_number(b.law_number):
        return False
    if a.law_year != b.law_year:
        return False
    if law_type in NATIONAL_TYPES:
        return True
    head = issuer_head(a)
    return head is not None and head == issuer_head(b)


__all__ = ["RegulationIdentity", "issuer_head", "same_regulation"]
