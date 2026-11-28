"""Search aliases and query-parser fields, and fields that are not indexed (item 13)."""

from __future__ import annotations

import pytest

from .harness import Outcome
from .probes import ALIASES, ProbeResults

pytestmark = pytest.mark.live

#: Stored fields the schema marks as not indexed (scripts/schema_report.py lists them).
NOT_INDEXED = ("links_data", "page_range")


@pytest.mark.parametrize("alias", ALIASES)
def test_search_alias(probes: ProbeResults, alias: str) -> None:
    """The search field (arxiv, collection, affil, inst, orcid, full, abs) is accepted and matches a pinned record.

    The value searched for is taken from the record's own fields (identifier,
    database, aff, institution, orcid_*, title). Depends on it: the
    VirtualField of the same name in models/document.py.
    """
    probes.check(f"alias_{alias}")


def test_not_indexed_fields_are_returned(full_records: Outcome) -> None:
    """links_data and page_range (stored but not indexed) are returned by the default fl for some pinned record.

    Depends on it: these fields being stored Document fields that are fetched
    (their docstrings say "Returned, but not searchable").
    """
    full_records.require("the default field list was rejected")
    absent = [name for name in NOT_INDEXED if not any(doc.get(name) for doc in full_records.docs)]
    assert not absent, full_records.explain(f"never returned for the pinned records: {absent}")
