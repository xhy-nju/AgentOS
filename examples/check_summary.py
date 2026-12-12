"""Recalculate the reported comparison from the public AppWorld aggregates."""

import csv
from decimal import Decimal
from pathlib import Path


SUMMARY = Path(__file__).resolve().parents[1] / "docs" / "results" / "summary.csv"


def main():
    with SUMMARY.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if [row["mode"] for row in rows] != ["B0", "B1", "B2"]:
        raise ValueError("Expected one row for each of B0, B1, B2")
    results = {}
    print("Mode  Passed   TGC     Checks     Calls  Step stops   CNY   CNY/pass")
    for row in rows:
        mode = row.pop("mode")
        n = {key: int(value) for key, value in row.items()}
        passed, tasks = n["passed"], n["tasks"]
        checks, total = n["checks_passed"], n["checks_total"]
        if not (0 < passed <= tasks == 168 and 0 <= checks <= total == 1077
                and 0 <= n["step_exhausted"] <= tasks and 0 <= n["model_calls"] <= 18 * tasks
                and min(n["input_tokens"], n["output_tokens"]) >= 0):
            raise ValueError(f"Invalid test_normal counts for {mode}")
        # Fixed comparison rates in CNY per million tokens, without cache discounts.
        cost = Decimal(2 * n["input_tokens"] + 8 * n["output_tokens"]) / 1_000_000
        rate = Decimal(passed) / tasks
        results[mode] = (passed, rate, cost)
        print(f"{mode}    {passed}/{tasks}   {rate:.2%}  {checks}/{total}   "
              f"{n['model_calls']:5}  {n['step_exhausted']:7}    {cost:6.2f}   {cost / passed:.3f}")
    passed, rate, cost = results["B2"]
    for mode in ("B0", "B1"):
        base_passed, base_rate, base_cost = results[mode]
        print(f"B2 vs {mode}: {passed - base_passed:+} tasks, {(rate - base_rate) * 100:+.2f} pp, "
              f"cost {cost / base_cost - 1:+.2%}, "
              f"cost/pass {(cost / passed) / (base_cost / base_passed) - 1:+.2%}")


if __name__ == "__main__":
    main()
