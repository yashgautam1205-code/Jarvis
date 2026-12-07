import json

import pytest
from sqlalchemy import select

from app.core.database import async_session_factory
from app.memory.models import ResearchRun, ResearchSource
from app.research.contradictions import analyze_source_claims
from app.research.repository import record_tool_research


def test_source_claims_normalize_quantities_and_ignore_duplicate_copies():
    duplicate_excerpt = "Population: 5 million people"
    analysis = analyze_source_claims([
        {
            "url": "https://example.org/report?utm_source=copy",
            "content_excerpt": duplicate_excerpt,
        },
        {
            "url": "https://mirror.example.org/report",
            "content_excerpt": duplicate_excerpt,
        },
        {
            "url": "https://other.example.org/report",
            "content_excerpt": "Population: 7,000,000 people",
        },
    ])

    assert analysis["evidence_status"] == "contradictions_detected"
    contradiction = analysis["contradictions"][0]
    assert contradiction["claim"] == "population"
    assert {
        value["normalized_value"] for value in contradiction["values"]
    } == {"5000000 people", "7000000 people"}
    assert all(value["independent_source_count"] == 1 for value in contradiction["values"])
    assert contradiction["confidence"] == "low"


def test_ambiguous_dates_are_reported_as_uncertain_not_as_conflicts():
    analysis = analyze_source_claims([
        {
            "url": "https://example.org/one",
            "content_excerpt": "Launch date: 03/04/2025",
        },
        {
            "url": "https://example.org/two",
            "content_excerpt": "Launch date: 2025-04-03",
        },
    ])

    assert analysis["evidence_status"] == "claims_detected_no_conflict"
    assert analysis["contradictions"] == []
    assert analysis["uncertain_claims"] == [{
        "claim": "launch date",
        "value": "03/04/2025",
        "source_url": "https://example.org/one",
        "reason": "ambiguous_date_format",
    }]


def test_conflicting_values_within_one_source_are_still_reported():
    analysis = analyze_source_claims([{
        "url": "https://example.org/report",
        "content_excerpt": "Launch date: 2025-01-01\nLaunch date: 2025-02-01",
    }])

    assert analysis["evidence_status"] == "contradictions_detected"
    assert len(analysis["contradictions"]) == 1
    assert {
        value["independent_source_count"]
        for value in analysis["contradictions"][0]["values"]
    } == {1}


@pytest.mark.asyncio
async def test_research_persistence_records_conflicts_dates_and_retrieval():
    result = {
        "success": True,
        "provider": "olostep",
        "sources": [
            {
                "title": "First source",
                "url": "https://example.org/first",
                "date": "2025-01-02",
            },
            {
                "title": "Second source",
                "url": "https://example.org/second",
                "date": "2025-02-03",
            },
        ],
        "results": [
            {
                "url": "https://example.org/first",
                "content": "Launch date: 2025-01-01",
            },
            {
                "url": "https://example.org/second",
                "content": "Launch date: 2025-02-01",
            },
        ],
    }
    async with async_session_factory() as db:
        await record_tool_research(
            db,
            "olostep_search",
            {"query": "synthetic test"},
            result,
            owner_user_id="contradiction-test-owner",
        )
        await db.commit()

    async with async_session_factory() as db:
        run = (
            await db.execute(
                select(ResearchRun).where(
                    ResearchRun.owner_user_id == "contradiction-test-owner"
                )
            )
        ).scalar_one()
        sources = (
            await db.execute(
                select(ResearchSource).where(
                    ResearchSource.research_run_id == run.id
                )
            )
        ).scalars().all()

    report = json.loads(run.report)
    assert report["evidence_status"] == "contradictions_detected"
    assert len(report["contradictions"]) == 1
    assert all(source.is_conflicting for source in sources)
    assert {source.publication_date for source in sources} == {"2025-01-02", "2025-02-03"}
    assert all(source.retrieved_at is not None for source in sources)
    assert result["contradiction_analysis"] == report
