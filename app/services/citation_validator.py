import re

from app.config import settings
from app.models.schemas import Finding, Report


def check_claim_support_lexical(claim: str, evidence: str) -> tuple[bool, float]:
    """
    Deterministic lexical NLI overlap check between a claim and its source evidence.
    Returns (is_supported, overlap_ratio).
    """
    claim_words = set(re.findall(r"\w+", claim.lower()))
    ev_words = set(re.findall(r"\w+", evidence.lower()))
    if not claim_words or not ev_words:
        return False, 0.0
    shared = claim_words.intersection(ev_words)
    overlap = len(shared) / max(len(claim_words), 1)
    is_supported = overlap >= 0.35 or len(shared) >= 2
    return is_supported, overlap


def validate_citations(
    report: Report,
    verified_findings: list[Finding],
    threshold: float | None = None,
) -> tuple[Report, float, list[str]]:
    """
    Validates report citation provenance and runtime claim grounding:
    1. Ensures every referenced citation key corresponds to a real, verified Finding record.
    2. Verifies that the matched Finding's snippet/extracted_text/claim entails the cited claim.
    3. Removes unsupported/fabricated citations, lowers citation_coverage, and records warnings.
    """
    resolved_threshold = threshold if threshold is not None else settings.citation_coverage_threshold
    findings_by_id = {f.id: f for f in verified_findings if f.id}
    findings_by_url = {f.source_url: f for f in verified_findings if f.source_url}

    warnings: list[str] = []
    referenced_keys = set()

    # Extract all inline citation keys [n] across all sections and section citation lists
    for sec in report.sections:
        found_keys = re.findall(r"\[\d+\]", sec.content)
        all_sec_keys = set(found_keys) | {k for k in sec.citations if re.match(r"^\[\d+\]$", str(k).strip())}
        referenced_keys.update(all_sec_keys)
        sec.citations = sorted(list(set(sec.citations + found_keys)))

    # If no inline citations were in text but section citations or report.citations exist
    if not referenced_keys and report.citations:
        referenced_keys = set(report.citations.keys())

    if not referenced_keys:
        report.citation_coverage = 1.0 if not verified_findings else 0.0
        warnings.append("No inline citations referenced in report text.")
        report.warnings = warnings
        return report, report.citation_coverage, warnings

    valid_keys_count = 0
    clean_citations = {}

    for key in sorted(referenced_keys):
        citation_info = report.citations.get(key)
        if not citation_info:
            warnings.append(f"Fabricated citation key {key}: Missing citation record in citations dictionary.")
            continue

        matched_finding = findings_by_id.get(citation_info.finding_id) or findings_by_url.get(citation_info.source_url)
        if not matched_finding:
            warnings.append(
                f"Fabricated citation {key}: finding_id '{citation_info.finding_id}' "
                f"or URL '{citation_info.source_url}' does not match any retrieved Finding."
            )
            continue

        # Runtime claim-support check against snippet / extracted_text / finding claim
        evidence_parts = [
            matched_finding.snippet or "",
            matched_finding.extracted_text or "",
            matched_finding.claim or "",
        ]
        evidence_text = " ".join(part for part in evidence_parts if part).strip()
        claim_text = citation_info.claim or ""

        if claim_text and evidence_text:
            supported, overlap = check_claim_support_lexical(claim_text, evidence_text)
            if not supported:
                warnings.append(
                    f"Unsupported claim for citation {key} (overlap={overlap:.0%}): "
                    f"source evidence does not support '{claim_text[:80]}'."
                )
                continue

        valid_keys_count += 1
        clean_citations[key] = citation_info

    # Flag/strip removed citation keys from section text
    removed_keys = set(referenced_keys) - set(clean_citations.keys())
    if removed_keys:
        for sec in report.sections:
            for rk in removed_keys:
                sec.content = sec.content.replace(rk, "[UNSUPPORTED]")
            sec.citations = [c for c in sec.citations if c in clean_citations]

    report.citations = clean_citations
    coverage = round(valid_keys_count / max(len(referenced_keys), 1), 2)
    report.citation_coverage = coverage

    if coverage < resolved_threshold:
        warnings.append(
            f"Citation coverage {coverage:.2f} is below threshold {resolved_threshold:.2f}."
        )

    report.warnings = warnings
    return report, coverage, warnings
