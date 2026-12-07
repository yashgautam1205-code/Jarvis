"""Deterministic, conservative checks for repeated labelled facts in sources."""

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_LABEL_VALUE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 _./-]{1,79})\s*[:=]\s*(.{1,160}?)\s*$")
_NUMBER_VALUE = re.compile(
    r"^(?P<currency>[$€£])?\s*(?P<number>-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?P<scale>thousand|million|billion|k|m|bn)?"
    r"\s*(?P<unit>%|percent|[A-Za-z][A-Za-z0-9/-]*)?\s*$",
    re.IGNORECASE,
)
_SCALE = {
    "thousand": Decimal("1000"),
    "k": Decimal("1000"),
    "million": Decimal("1000000"),
    "m": Decimal("1000000"),
    "billion": Decimal("1000000000"),
    "bn": Decimal("1000000000"),
}
_CURRENCY = {"$": "usd", "€": "eur", "£": "gbp"}


def _normalize_label(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


def normalize_source_url(value: str) -> str:
    parsed = urlsplit(value)
    query = [
        (key, item)
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_")
        and key.casefold() not in {"gclid", "fbclid", "mc_cid", "mc_eid"}
    ]
    return urlunsplit((
        parsed.scheme.casefold(),
        parsed.netloc.casefold(),
        parsed.path.rstrip("/") or "/",
        urlencode(sorted(query)),
        "",
    ))


def _normalize_fact_value(value: str) -> tuple[str | None, str | None]:
    cleaned = value.strip().strip("\"'").rstrip(" .;")
    for date_format in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, date_format).date().isoformat(), None
        except ValueError:
            pass

    slash_dates = []
    for date_format in ("%m/%d/%Y", "%d/%m/%Y"):
        try:
            slash_dates.append(datetime.strptime(cleaned, date_format).date().isoformat())
        except ValueError:
            continue
    unique_slash_dates = set(slash_dates)
    if len(unique_slash_dates) == 1:
        return next(iter(unique_slash_dates)), None
    if len(unique_slash_dates) > 1:
        return None, "ambiguous_date_format"

    match = _NUMBER_VALUE.fullmatch(cleaned)
    if match:
        try:
            number = Decimal(match.group("number").replace(",", ""))
        except InvalidOperation:
            return cleaned.casefold(), None
        scale = (match.group("scale") or "").casefold()
        number *= _SCALE.get(scale, Decimal("1"))
        unit = (match.group("unit") or "").casefold()
        if unit == "percent":
            unit = "%"
        currency = match.group("currency")
        if currency:
            unit = _CURRENCY[currency] if not unit else f"{_CURRENCY[currency]} {unit}"
        normalized_number = format(number.normalize(), "f")
        return f"{normalized_number} {unit}".strip(), None

    return " ".join(re.sub(r"[\W_]+", " ", cleaned.casefold()).split()), None


def _independent_source_id(source: dict[str, Any]) -> str:
    content = source.get("content_excerpt")
    if isinstance(content, str) and content.strip():
        return "content:" + " ".join(content.casefold().split())
    url = source.get("url")
    return "url:" + normalize_source_url(url) if isinstance(url, str) else "unknown"


def analyze_source_claims(sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare only explicit label/value lines and preserve the evidence trail."""
    claim_sources: dict[str, dict[str, dict[str, Any]]] = {}
    uncertain_claims: list[dict[str, Any]] = []
    for source in sources:
        excerpt = source.get("content_excerpt")
        url = source.get("url")
        if not isinstance(excerpt, str) or not isinstance(url, str):
            continue
        source_id = _independent_source_id(source)
        for line in excerpt.splitlines():
            match = _LABEL_VALUE.fullmatch(line)
            if not match:
                continue
            label = _normalize_label(match.group(1))
            if not label:
                continue
            raw_value = match.group(2).strip()
            normalized_value, uncertainty = _normalize_fact_value(raw_value)
            if uncertainty:
                uncertain_claims.append({
                    "claim": label,
                    "value": raw_value,
                    "source_url": url,
                    "reason": uncertainty,
                })
                continue
            if not normalized_value:
                continue
            claim_sources.setdefault(label, {}).setdefault(
                normalized_value,
                {"value": raw_value, "source_ids": set(), "source_urls": set()},
            )
            value_entry = claim_sources[label][normalized_value]
            value_entry["source_ids"].add(source_id)
            value_entry["source_urls"].add(url)

    claims = []
    contradictions = []
    for label, values in sorted(claim_sources.items()):
        claim = {
            "claim": label,
            "confidence": "low",
            "extraction_method": "label_value_line",
            "values": [
                {
                    "normalized_value": normalized,
                    "reported_value": item["value"],
                    "source_urls": sorted(item["source_urls"]),
                    "independent_source_count": len(item["source_ids"]),
                }
                for normalized, item in sorted(values.items())
            ],
        }
        claims.append(claim)
        if len(values) > 1:
            contradictions.append(claim)

    evidence_status = (
        "contradictions_detected"
        if contradictions
        else "claims_detected_no_conflict"
        if claims
        else "no_structured_claims_detected"
    )
    return {
        "evidence_status": evidence_status,
        "claims": claims,
        "contradictions": contradictions,
        "uncertain_claims": uncertain_claims,
        "limitations": [
            "Only explicit label/value lines are compared.",
            "Extracted claims are heuristic and require source-level verification.",
            "Exact duplicate excerpts are not counted as independent sources.",
        ],
    }
