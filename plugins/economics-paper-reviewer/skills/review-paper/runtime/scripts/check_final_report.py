from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


MIN_REPORT_CHARS = 2000
DEFAULT_REQUIRED_HEADINGS = [
    "## Executive Summary",
    "## Highest-Priority Cross-Agent Findings",
    "## Suggested Revision Priorities",
    "## Additional Findings",
]
REVIEW_SCOPE_HEADINGS = (
    "## Appendix: Review Scope and Limitations",
    "## Review Configuration",
)
GRAMMAR_APPENDIX_HEADING = "## Appendix: Grammar and Copyediting Issues"
TRACEABILITY_APPENDIX_HEADING = "## Appendix: Traceability Map"
EXTERNAL_SOURCES_APPENDIX_RE = re.compile(r"^## Appendix: External Sources", re.MULTILINE)
HEADING_RE = re.compile(r"^## ", re.MULTILINE)
URL_RE = re.compile(r"https?://[^\s<>\]`]+")
DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
# A single-label URL prefix, an interrupted dot, and a visible domain tail and path.
SPLIT_DOMAIN_URL_RE = re.compile(
    rf"https?://{DOMAIN_LABEL}(?:\.[ \t]+|[ \t]+\.[ \t]*)"
    rf"(?:{DOMAIN_LABEL}\.)*[A-Za-z]{{2,63}}/[^\s<>\]`\"'“”‘’)]+"
)
QUOTED_ADDRESS_END = {"`": "`", '"': '"', "'": "'", "“": "”", "‘": "’"}
MALFORMED_ADDRESS_CONTEXT_RE = re.compile(
    r"\b(?:malformed|broken|split|invalid)[ \t]+(?:url|address|link)[ \t]*:?[ \t]*$",
    re.IGNORECASE,
)
CANONICAL_ID_RE = re.compile(r"\bCANON-\d{3}\b")
SOURCE_ID_RE = re.compile(
    r"\b[a-z][a-z0-9_]*:(?:[A-Z][A-Z0-9_-]*-\d{3}|claim_evidence_\d{3}|NA-\d{3})\b"
)

META_NOTE_RE = re.compile(
    r"\b(?:done\.|wrote the final|report (?:is|was) saved|saved to|appears only under ignored status)\b",
    re.IGNORECASE,
)


def bundle_has_copyedit_findings(bundle: dict) -> bool:
    return any(
        finding.get("issue_class") == "copyedit_issue"
        for finding in bundle.get("canonical_findings", [])
        if isinstance(finding, dict)
    )


def external_source_urls(bundle: dict) -> set[str]:
    urls = set()
    for finding in bundle.get("canonical_findings", []):
        if not isinstance(finding, dict):
            continue
        for source in finding.get("source_objects", []) or []:
            source_object = source.get("source_object") or {}
            url = source_object.get("url")
            if isinstance(url, str) and url.strip():
                urls.add(url.strip())
    return urls


def is_split_domain_url(text: str, url: re.Match[str]) -> bool:
    start = url.start()
    split = SPLIT_DOMAIN_URL_RE.match(text, start)
    if split is None:
        return False
    if not url.group(0).endswith("."):
        return True

    # A dot followed by whitespace can also end a sentence after a valid URL.
    closing_quote = QUOTED_ADDRESS_END.get(text[start - 1]) if start else None
    if closing_quote and text.startswith(closing_quote, split.end()):
        return True
    line_start = text.rfind("\n", 0, start) + 1
    return MALFORMED_ADDRESS_CONTEXT_RE.search(text, line_start, start) is not None


def urls_in_text(text: str) -> set[str]:
    urls = set()
    for match in URL_RE.finditer(text):
        if is_split_domain_url(text, match):
            continue
        url = match.group(0).rstrip(".,;:")
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        if url:
            urls.add(url)
    return urls


def external_sources_appendix_text(text: str) -> str:
    match = EXTERNAL_SOURCES_APPENDIX_RE.search(text)
    if not match:
        return ""
    next_heading = HEADING_RE.search(text, match.end())
    end = next_heading.start() if next_heading else len(text)
    return text[match.start():end]


def heading_section_text(text: str, heading: str) -> str:
    start = text.find(heading)
    if start < 0:
        return ""
    next_heading = HEADING_RE.search(text, start + len(heading))
    end = next_heading.start() if next_heading else len(text)
    return text[start:end]


def traceability_failures(text: str, bundle: dict) -> list[str]:
    failures = []
    appendix = heading_section_text(text, TRACEABILITY_APPENDIX_HEADING)
    if not appendix:
        return [f"missing traceability appendix heading: {TRACEABILITY_APPENDIX_HEADING}"]

    body = text.replace(appendix, "", 1)
    if CANONICAL_ID_RE.search(body) or SOURCE_ID_RE.search(body):
        failures.append("canonical and source finding identifiers must appear only in the traceability appendix")

    expected_by_canonical = {}
    expected_source_ids = set()
    for finding in bundle.get("canonical_findings", []):
        if not isinstance(finding, dict):
            continue
        canonical_id = finding.get("canonical_id")
        if not canonical_id:
            continue
        source_ids = {
            f"{source.get('reviewer')}:{source.get('id')}"
            for source in finding.get("source_findings", [])
            if source.get("reviewer") and source.get("id")
        }
        if str(canonical_id) in expected_by_canonical:
            failures.append(f"duplicate canonical identifier in bundle: {canonical_id}")
        expected_by_canonical[str(canonical_id)] = source_ids
        expected_source_ids.update(source_ids)

    actual_canonical_ids = set(CANONICAL_ID_RE.findall(appendix))
    unknown_canonical_ids = actual_canonical_ids - set(expected_by_canonical)
    for canonical_id in sorted(unknown_canonical_ids):
        failures.append(f"unknown canonical identifier in traceability appendix: {canonical_id}")

    actual_source_ids = set(SOURCE_ID_RE.findall(appendix))
    for source_id in sorted(actual_source_ids - expected_source_ids):
        failures.append(f"unknown source finding identifier in traceability appendix: {source_id}")

    # Identity belongs to the designated fields, not explanatory prose. A reason
    # may cite another known ID without creating a second disposition or mapping.
    table_rows = []
    columns = None
    for line in appendix.splitlines():
        if not line.strip().startswith("|"):
            if line.strip():
                columns = None
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if "Canonical ID" in cells and "Source finding IDs" in cells:
            columns = (cells.index("Canonical ID"), cells.index("Source finding IDs"))
            continue
        if columns is None or max(columns) >= len(cells):
            continue
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        ids = CANONICAL_ID_RE.findall(cells[columns[0]])
        if len(ids) != 1:
            failures.append("traceability row requires exactly one canonical identifier in its Canonical ID column")
        table_rows.append((ids, set(SOURCE_ID_RE.findall(cells[columns[1]]))))
    for canonical_id, expected_sources in expected_by_canonical.items():
        matching_rows = [row for row in table_rows if canonical_id in row[0]]
        if not matching_rows:
            failures.append(f"missing canonical identifier from traceability table: {canonical_id}")
            continue
        if len(matching_rows) != 1:
            failures.append(f"canonical identifier must appear in exactly one traceability row: {canonical_id}")
            continue
        row_sources = matching_rows[0][1]
        for source_id in sorted(expected_sources - row_sources):
            failures.append(f"missing source finding identifier from {canonical_id} row: {source_id}")
        for source_id in sorted(row_sources - expected_sources):
            failures.append(f"source finding identifier is mapped to the wrong canonical row {canonical_id}: {source_id}")
    return failures


def successful_empty_bundle(bundle: dict | None) -> bool:
    """Only waive report padding for a validated, successful no-findings run."""
    if not bundle or bundle.get("canonical_findings") != []:
        return False
    sources = bundle.get("source_reviewer_outputs")
    return isinstance(sources, list) and bool(sources) and all(
        isinstance(source, dict) and source.get("run_status") == "ok"
        and source.get("finding_count") == 0 for source in sources
    )


def report_min_chars(bundle: dict | None = None, override: int | None = None) -> int:
    if override is not None:
        return override
    return 0 if successful_empty_bundle(bundle) else MIN_REPORT_CHARS


def report_failures(text: str, *, bundle: dict | None = None, min_chars: int | None = None,
                    decisions: dict | None = None) -> list[str]:
    failures = []
    if decisions is not None:
        from editor_decisions import decision_errors, render
        failures.extend(decision_errors(decisions, bundle))
        if not failures and render(decisions, bundle) != text:
            failures.append("Report differs from deterministic rendering of editorial decisions")
        min_chars = 0  # Accountable treatment, not padding, is the current contract.
    min_chars = report_min_chars(bundle, min_chars)
    if len(text.strip()) < min_chars:
        failures.append(f"report is too short: {len(text.strip())} chars < {min_chars}")
    if META_NOTE_RE.search(text):
        failures.append("report appears to contain a run-status/meta note")
    for heading in DEFAULT_REQUIRED_HEADINGS:
        if heading not in text:
            failures.append(f"missing required heading: {heading}")
    if not any(heading in text for heading in REVIEW_SCOPE_HEADINGS):
        failures.append(
            "missing review-scope heading: expected Appendix: Review Scope and Limitations "
            "or legacy Review Configuration"
        )
    if successful_empty_bundle(bundle):
        if not text.lstrip().startswith("# Multi-Agent Paper Review Report"):
            failures.append("missing report title")
    # Required sections need content, whether it comes from an introduction or
    # rendered treatments. Finding IDs elsewhere do not rescue a headings-only stub.
    content_headings = [*DEFAULT_REQUIRED_HEADINGS, TRACEABILITY_APPENDIX_HEADING,
                        *(heading for heading in REVIEW_SCOPE_HEADINGS if heading in text)]
    for heading in content_headings:
        section = heading_section_text(text, heading)
        if section and not any(
            line.strip() and not re.match(r"^\s*#{1,6}(?:\s|$)", line)
            for line in section[len(heading):].splitlines()
        ):
            failures.append(f"empty report section: {heading}")
    # A genuinely empty validated bundle has no identifiers to cite. Do not force
    # an editor to invent a finding merely to satisfy the smoke check.
    expects_identifiers = bundle is None or bundle.get("canonical_findings") != []
    if expects_identifiers and not re.search(r"\b(?:CANON-\d{3}|[A-Z]+-[A-Z]+-\d{3}|claim_evidence_\d{3}|NA-\d{3})\b", text):
        failures.append("report does not mention canonical or source finding identifiers")

    if bundle:
        failures.extend(traceability_failures(text, bundle))
        if bundle_has_copyedit_findings(bundle) and GRAMMAR_APPENDIX_HEADING not in text:
            failures.append(f"missing grammar appendix heading: {GRAMMAR_APPENDIX_HEADING}")
        bundle_urls = external_source_urls(bundle)
        appendix = external_sources_appendix_text(text)
        appendix_urls = urls_in_text(appendix)
        body_text = text.replace(appendix, "") if appendix else text
        cited_bundle_urls = urls_in_text(body_text) & bundle_urls
        unknown_urls = urls_in_text(text) - bundle_urls
        for url in sorted(unknown_urls):
            failures.append(f"report cites URL not present in reviewer evidence: {url}")
        if cited_bundle_urls and not appendix:
            failures.append("missing external-sources appendix heading despite external source URLs cited in report")
        for url in sorted(cited_bundle_urls - appendix_urls):
            failures.append(f"missing external source URL from external-sources appendix: {url}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke-check that an editor output is a real report.")
    parser.add_argument("--input", required=True)
    parser.add_argument("--bundle", default=None, help="Optional normalized bundle for traceability coverage checks.")
    parser.add_argument("--decisions", default=None, help="Validate current structured decisions and exact rendered prose.")
    parser.add_argument("--min-chars", type=int, default=None,
                        help="Override length floor; default 2000 except successful no-findings bundles.")
    args = parser.parse_args()

    path = Path(args.input)
    if not path.exists():
        raise FileNotFoundError(f"Report not found: {path}")

    text = path.read_text(encoding="utf-8")
    bundle = None
    if args.bundle:
        bundle_path = Path(args.bundle)
        if not bundle_path.exists():
            raise FileNotFoundError(f"Bundle not found: {bundle_path}")
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))

    decisions = json.loads(Path(args.decisions).read_text(encoding="utf-8")) if args.decisions else None
    failures = report_failures(text, bundle=bundle, min_chars=args.min_chars, decisions=decisions)

    if failures:
        print("INVALID")
        for failure in failures:
            print(f"- {failure}")
        return 1

    print("VALID")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
