"""Conservative source metadata helpers; these do not infer credibility scores."""

from urllib.parse import urlsplit


def source_metadata(url: str, publication_date: str | None = None) -> dict[str, str]:
    """Classify only verifiable domain signals and state when freshness is unknown."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if _has_domain_suffix(host, (".gov", ".gov.in", ".gov.uk", ".gc.ca", ".gouv.fr")):
        source_type = "government-domain"
    elif _has_domain_suffix(host, (".edu", ".ac.in", ".ac.uk", ".edu.au")):
        source_type = "academic-domain"
    else:
        source_type = "other"

    return {
        "source_type": source_type,
        "freshness": "publication_date_provided" if publication_date else "publication_date_unknown",
    }


def _has_domain_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host.endswith(suffix) for suffix in suffixes)
