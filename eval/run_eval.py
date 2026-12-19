import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

# Ensure project root is in path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import scan_code
from app.parser import extract_imports, to_pypi_name
from app.schemas import ScanRequest

DATA_PATH = os.path.join(os.path.dirname(__file__), "snippets.jsonl")
RESULTS_PATH = os.path.join(os.path.dirname(__file__), "results.json")


def load_snippets(path: str = DATA_PATH) -> List[Dict[str, Any]]:
    snippets = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                snippets.append(json.loads(line))
    return snippets


def compute_dataset_stats(snippets: List[Dict[str, Any]]) -> Dict[str, int]:
    num_fake_packages = 0
    num_real_packages = 0
    unique_fakes = set()
    unique_reals = set()

    for entry in snippets:
        fakes = set(entry.get("fake_packages", []))
        num_fake_packages += len(fakes)
        unique_fakes.update(fakes)

        seen_in_snippet = set()
        for imp in extract_imports(entry["code"]):
            pkg = to_pypi_name(imp)
            if pkg in seen_in_snippet:
                continue
            seen_in_snippet.add(pkg)
            if pkg not in fakes:
                num_real_packages += 1
                unique_reals.add(pkg)

    return {
        "num_snippets": len(snippets),
        "num_fake_packages": num_fake_packages,
        "num_real_packages": num_real_packages,
        "unique_fake_packages": len(unique_fakes),
        "unique_real_packages": len(unique_reals),
    }


def evaluate_mode(snippets: List[Dict[str, Any]], mode: str = "rule") -> Dict[str, Any]:
    tp = 0
    fp = 0
    fn = 0
    tn = 0
    flagged_count = 0
    total_tool_calls = 0
    tokens_list: List[int] = []
    agent_llms = set()
    latencies: List[float] = []
    per_scan: List[Dict[str, Any]] = []

    for entry in snippets:
        code = entry["code"]
        expected_fakes = set(entry.get("fake_packages", []))

        start_time = time.perf_counter()
        report = scan_code(ScanRequest(code=code), mode=mode)
        latency = time.perf_counter() - start_time
        latencies.append(latency)

        scan_tool_calls = int(getattr(report, "tool_calls", 0) or 0)
        scan_tokens: Optional[int] = getattr(report, "tokens", None)
        scan_agent_llm: Optional[str] = getattr(report, "agent_llm", None)

        total_tool_calls += scan_tool_calls
        if isinstance(scan_tokens, int):
            tokens_list.append(scan_tokens)
        if scan_agent_llm:
            agent_llms.add(scan_agent_llm)

        per_scan.append({
            "id": entry.get("id"),
            "tool_calls": scan_tool_calls,
            "tokens": scan_tokens,
            "latency": round(latency, 4),
            "agent_llm": scan_agent_llm,
        })

        findings_by_pkg = {f.package: f for f in report.findings}

        for pkg, finding in findings_by_pkg.items():
            is_flagged = finding.verdict in ("suspicious", "hallucinated")
            if is_flagged:
                flagged_count += 1
            is_truth_fake = pkg in expected_fakes

            if is_flagged and is_truth_fake:
                tp += 1
            elif is_flagged and not is_truth_fake:
                fp += 1
            elif not is_flagged and is_truth_fake:
                fn += 1
            else:
                tn += 1

        # Check for expected fakes that weren't even in findings
        for fake_pkg in expected_fakes:
            if fake_pkg not in findings_by_pkg:
                fn += 1

    precision = tp / (tp + fp) if (tp + fp) > 0 else 1.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 1.0
    f1 = 2 * (precision * recall) / (precision + recall) if (precision + recall) > 0 else 0.0
    fpr = fp / (fp + tn) if (fp + tn) > 0 else 0.0
    avg_latency = sum(latencies) / len(latencies) if latencies else 0.0
    avg_tool_calls_per_flagged = total_tool_calls / flagged_count if flagged_count > 0 else 0.0

    result: Dict[str, Any] = {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "false_positive_rate": round(fpr, 4),
        "avg_latency": round(avg_latency, 4),
        "total_tool_calls": total_tool_calls,
        "avg_tool_calls_per_flagged_package": round(avg_tool_calls_per_flagged, 4),
        "total_tokens": sum(tokens_list) if tokens_list else None,
        "per_scan": per_scan,
    }
    if mode == "agent":
        result["agent_llm"] = ", ".join(sorted(agent_llms)) if agent_llms else "none"
    return result


def format_markdown_table(results: Dict[str, Any]) -> str:
    lines = [
        "| Mode | Precision | Recall | F1 Score | False Positive Rate | Avg Latency (s) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for mode in ("rule", "agent"):
        if mode not in results:
            continue
        metrics = results[mode]
        mode_label = "Rule Mode" if mode == "rule" else "Agent Mode"
        lines.append(
            f"| **{mode_label}** | {metrics['precision']:.2f} | {metrics['recall']:.2f} | "
            f"{metrics['f1']:.2f} | {metrics['false_positive_rate']:.2f} | {metrics['avg_latency']:.4f}s |"
        )
    return "\n".join(lines)


def run_eval() -> Dict[str, Any]:
    snippets = load_snippets()
    dataset_stats = compute_dataset_stats(snippets)
    results: Dict[str, Any] = {"dataset": dataset_stats}

    print(
        f"Dataset: {dataset_stats['num_snippets']} snippets, "
        f"{dataset_stats['num_fake_packages']} fake packages, "
        f"{dataset_stats['num_real_packages']} real packages "
        f"({dataset_stats['unique_real_packages']} unique)"
    )

    for mode in ["rule", "agent"]:
        print(f"Evaluating {mode} mode on {len(snippets)} snippets...")
        results[mode] = evaluate_mode(snippets, mode=mode)

    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    agent_metrics = results["agent"]
    print(
        f"Agent details: agent_llm={agent_metrics.get('agent_llm')}, "
        f"total_tool_calls={agent_metrics['total_tool_calls']}, "
        f"avg_tool_calls_per_flagged_package={agent_metrics['avg_tool_calls_per_flagged_package']:.4f}, "
        f"total_tokens={agent_metrics['total_tokens']}"
    )

    table = format_markdown_table(results)
    print("\nBenchmark Results:")
    print(table)
    return results


if __name__ == "__main__":
    run_eval()
