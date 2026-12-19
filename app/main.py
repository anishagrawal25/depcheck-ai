import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from app.agent.graph import investigate_package, pop_last_investigation_meta
from app.agent.llm import get_agent_model_name
from app.checks.osv import check_vulnerabilities
from app.checks.pypi import get_package_signals
from app.checks.typosquat import find_similar
from app.llm import explain_finding
from app.parser import extract_imports, to_pypi_name
from app.schemas import Finding, ScanReport, ScanRequest
from app.scoring import score_package

app = FastAPI(title="depcheck-ai", version="0.1.0")


def _inspect_package(pkg_name: str) -> Finding:
    signals = get_package_signals(pkg_name)
    similar = find_similar(pkg_name)
    vulns = check_vulnerabilities(pkg_name)
    return score_package(signals, similar=similar, vulnerabilities=vulns)


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.post("/scan", response_model=ScanReport)
def scan_code(
    req: ScanRequest,
    use_llm: bool = Query(default=False),
    mode: str = Query(default="rule"),
) -> ScanReport:
    scan_start = time.perf_counter()
    try:
        raw_imports = extract_imports(req.code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    seen_pkgs = set()
    unique_pkgs = []

    for imp in raw_imports:
        pkg = to_pypi_name(imp)
        if pkg not in seen_pkgs:
            seen_pkgs.add(pkg)
            unique_pkgs.append(pkg)

    if not unique_pkgs:
        return ScanReport(
            findings=[],
            scanned_imports=len(raw_imports),
            latency=round(time.perf_counter() - scan_start, 4),
        )

    with ThreadPoolExecutor() as executor:
        findings = list(executor.map(_inspect_package, unique_pkgs))

    agent_llm: Optional[str] = None
    total_tool_calls = 0
    total_tokens: Optional[int] = None

    if mode == "agent":
        load_dotenv()
        default_agent_llm = get_agent_model_name() if os.getenv("GEMINI_API_KEY", "").strip() else "none"
        updated_findings = []
        for finding in findings:
            if finding.verdict != "ok":
                pop_last_investigation_meta()
                updated_findings.append(investigate_package(finding, req.code))
                meta = pop_last_investigation_meta()
                if meta:
                    agent_llm = meta.get("agent_llm") or default_agent_llm
                    total_tool_calls += int(meta.get("tool_calls") or 0)
                    meta_tokens = meta.get("tokens")
                    if isinstance(meta_tokens, int):
                        total_tokens = (total_tokens or 0) + meta_tokens
            else:
                updated_findings.append(finding)
        findings = updated_findings
        if agent_llm is None:
            agent_llm = default_agent_llm
    elif use_llm:
        for finding in findings:
            if finding.verdict != "ok":
                exp = explain_finding(finding, req.code)
                if exp.explanation:
                    finding.reasons = [exp.explanation]
                if exp.suggested_fix:
                    finding.suggested_fix = exp.suggested_fix

    return ScanReport(
        findings=findings,
        scanned_imports=len(raw_imports),
        agent_llm=agent_llm,
        tool_calls=total_tool_calls,
        tokens=total_tokens,
        latency=round(time.perf_counter() - scan_start, 4),
    )
