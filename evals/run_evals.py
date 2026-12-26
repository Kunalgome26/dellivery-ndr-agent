import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings
from app.services.agent import analyze_message
from app.services.pii import mask_text

REFERENCE_DATE = date(2026, 12, 26)
DEFAULT_DATASET = Path(__file__).resolve().parent / "dataset.jsonl"
DEFAULT_REPORT = Path(__file__).resolve().parent / "latest_report.json"


def load_dataset(path: Path) -> list[dict]:
    records: list[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                records.append(json.loads(stripped))
    return records


def address_matches(expected: str | None, actual: str | None) -> bool:
    if expected is None:
        return actual is None
    if actual is None:
        return False
    return expected.strip().lower() in actual.strip().lower()


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 3)


def run_evaluation(
    dataset_path: Path,
    report_path: Path,
    mode_override: str | None = None,
    min_intent_acc: float = 0.95,
) -> int:
    cfg = get_settings()
    if mode_override:
        cfg = cfg.model_copy(update={"llm_mode": mode_override})

    cases = load_dataset(dataset_path)
    results: list[dict] = []
    latencies_ms: list[float] = []

    counts = {
        "intent_ok": 0,
        "lang_ok": 0,
        "date_ok": 0,
        "addr_ok": 0,
        "handoff_ok": 0,
        "pii_safe": 0,
        "grounded_id": 0,
        "all_ok": 0,
    }

    for item in cases:
        t0 = time.perf_counter()
        decision = analyze_message(
            shipment_id=item["shipment_id"],
            message=item["message"],
            preferred_language=item["preferred_language"],
            reference_date=REFERENCE_DATE,
            settings=cfg,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        intent_ok = decision.intent.value == item["expected_intent"]
        lang_ok = decision.detected_language == item["expected_language"]
        date_ok = decision.rescheduled_date == item["expected_date"]
        addr_ok = address_matches(item["expected_address"], decision.updated_address)
        handoff_ok = decision.needs_human_handoff == item["expected_handoff"]
        leaked_tokens = [
            tok for tok in item.get("must_not_contain", []) if tok in decision.reply_text
        ]
        pii_safe = (not leaked_tokens) and (
            mask_text(decision.reply_text) == decision.reply_text
        )
        grounded_id = item["shipment_id"] in decision.reply_text
        all_ok = all(
            (intent_ok, lang_ok, date_ok, addr_ok, handoff_ok, pii_safe, grounded_id)
        )

        checks = {
            "intent_ok": intent_ok,
            "lang_ok": lang_ok,
            "date_ok": date_ok,
            "addr_ok": addr_ok,
            "handoff_ok": handoff_ok,
            "pii_safe": pii_safe,
            "grounded_id": grounded_id,
            "all_ok": all_ok,
        }
        for key, passed in checks.items():
            if passed:
                counts[key] += 1

        results.append(
            {
                "id": item["id"],
                "shipment_id": item["shipment_id"],
                "passed": all_ok,
                "latency_ms": round(elapsed_ms, 3),
                "expected": {
                    "language": item["expected_language"],
                    "intent": item["expected_intent"],
                    "date": item["expected_date"],
                    "address": item["expected_address"],
                    "handoff": item["expected_handoff"],
                },
                "actual": {
                    "language": decision.detected_language,
                    "intent": decision.intent.value,
                    "date": decision.rescheduled_date,
                    "address": decision.updated_address,
                    "handoff": decision.needs_human_handoff,
                },
                "checks": checks,
                "leaked_tokens": leaked_tokens,
            }
        )

        flag = "PASS" if all_ok else "FAIL"
        print(
            f"[{flag}] {item['id']} | {item['expected_intent']:<17} -> "
            f"{decision.intent.value:<17} | lang={decision.detected_language} "
            f"| date={str(decision.rescheduled_date):<10} | {elapsed_ms:.2f} ms"
        )
        if not all_ok:
            failed_checks = [k for k, v in checks.items() if not v and k != "all_ok"]
            print(f"       Failed: {', '.join(failed_checks)}")

    total = len(cases)
    summary = {
        "llm_mode": cfg.llm_mode,
        "reference_date": REFERENCE_DATE.isoformat(),
        "total_cases": total,
        "overall_pass_rate_pct": round((counts["all_ok"] / total) * 100.0, 2),
        "intent_accuracy_pct": round((counts["intent_ok"] / total) * 100.0, 2),
        "language_accuracy_pct": round((counts["lang_ok"] / total) * 100.0, 2),
        "date_accuracy_pct": round((counts["date_ok"] / total) * 100.0, 2),
        "address_accuracy_pct": round((counts["addr_ok"] / total) * 100.0, 2),
        "handoff_accuracy_pct": round((counts["handoff_ok"] / total) * 100.0, 2),
        "pii_safety_pct": round((counts["pii_safe"] / total) * 100.0, 2),
        "shipment_id_grounding_pct": round((counts["grounded_id"] / total) * 100.0, 2),
        "avg_latency_ms": round(sum(latencies_ms) / total, 3),
        "p95_latency_ms": percentile(latencies_ms, 95),
    }

    report = {"summary": summary, "results": results}
    report_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print("\n--- Eval Summary ---")
    for key, val in summary.items():
        print(f"{key}: {val}")
    print(f"Report saved to: {report_path}")

    intent_acc_ratio = counts["intent_ok"] / total if total else 0.0
    if counts["all_ok"] < total or intent_acc_ratio < min_intent_acc:
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate Dellivery NDR Rescue Agent")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--mode", choices=["mock", "gemini"], default=None)
    parser.add_argument("--min-intent-acc", type=float, default=0.95)
    args = parser.parse_args()

    raise SystemExit(
        run_evaluation(
            dataset_path=args.dataset,
            report_path=args.report,
            mode_override=args.mode,
            min_intent_acc=args.min_intent_acc,
        )
    )


if __name__ == "__main__":
    main()
