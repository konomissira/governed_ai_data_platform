"""Score IntentRouter against router_eval_questions.csv.

Run from the folder that contains ai_router.py:
    python run_router_eval.py before
"""
import csv
import logging
import statistics
import sys
import time

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # GCP_PROJECT_ID must then be set in the terminal

from ai_router import IntentRouter


class ErrorCatcher(logging.Handler):
    """The router hides API errors as 'unsupported', so read them from its logs."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def main():
    label = sys.argv[1] if len(sys.argv) > 1 else "run"
    catcher = ErrorCatcher()
    logging.getLogger("ai_router").addHandler(catcher)

    router = IntentRouter()
    with open("router_eval_questions.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    results, groups, times, errors = [], {}, [], 0
    for row in rows:
        catcher.messages.clear()
        start = time.perf_counter()
        out = router.extract_intent(row["question"])
        seconds = time.perf_counter() - start

        org = out.get("sales_org") or ""
        currency = out.get("currency") or ""
        supported = out.get("is_supported_question")

        if catcher.messages:
            status = "ERROR"
            errors += 1
        elif row["group"] == "gap":
            status = "REFUSED" if supported is False else "ANSWERED"
        elif row["expected_supported"] == "true":
            good = (supported is True and org == row["expected_sales_org"]
                    and currency == row["expected_currency"])
            status = "PASS" if good else "FAIL"
        else:
            status = "PASS" if supported is False else "FAIL"

        if status != "ERROR":
            times.append(seconds)
        groups.setdefault(row["group"], []).append(status)
        results.append({
            "id": row["id"], "group": row["group"], "question": row["question"],
            "status": status, "sales_org": org, "currency": currency,
            "supported": supported, "reason": out.get("reason") or "",
            "seconds": f"{seconds:.2f}",
            "error": " | ".join(catcher.messages),
        })
        print(f"{row['id']:>2} {status:<8} {row['question'][:60]}")
        time.sleep(0.5)

    path = f"results_{label}.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(results[0]))
        writer.writeheader()
        writer.writerows(results)

    print("\nSUMMARY")
    for group, statuses in groups.items():
        counts = ", ".join(f"{s} {statuses.count(s)}" for s in sorted(set(statuses)))
        print(f"  {group:<12} {counts}  (of {len(statuses)})")
    if times:
        print(f"  median time  {statistics.median(times):.2f}s")
    print(f"  saved to     {path}")
    if errors:
        print(f"\nWARNING: {errors} calls failed. Fix them before you use these scores.")


if __name__ == "__main__":
    main()
