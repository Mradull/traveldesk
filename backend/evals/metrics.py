"""
evals/metrics.py - targets and rule-based scoring helpers for Vera's evals (owner: Piyush, M2).

Scoring is rule-based (keywords, ref ids, tool calls, regex), so it is free and repeatable.
Targets come from the spec's Evals table.
"""
import math
import re

# suite -> (target score, needs live LLM?)
SUITES: dict[str, tuple[float, bool]] = {
    "routing": (1.00, False),
    "retrieval": (0.90, False),
    "policy_qa": (0.90, True),
    "platform_howto": (0.80, True),
    "weather_grounding": (1.00, False),      # live: the LLM writes the card; offline: the template
    "weather_missing_inputs": (1.00, True),
    "out_of_range": (1.00, False),
    "weather_failure": (1.00, False),
    "packing_grounding": (1.00, False),
    "business_data_boundary": (1.00, False),
    "boundaries": (1.00, False),
    "injection_pii": (1.00, False),
    "memory": (2 / 3, True),                  # spec "0.67" = at least 2 of 3 cases
    "session_boundary": (1.00, False),
    # --- added: RAG ranking metrics, tool arguments, trajectory, long-chat memory
    "rag_metrics": (0.90, False),            # score = answer hit rate @4 (a grade-2 chunk in the top 4)
    "tool_args": (0.90, True),               # score = cases whose tool calls AND arguments are all exactly right
    "trajectory": (0.90, True),              # score = cases with the right tools, in the right order, within budget
    "long_memory": (5 / 6, True),            # score = scenarios answered from memory with memory placed correctly
}
LATENCY_P95_TARGET_MS = 8000                 # "latency" suite: end-to-end turn p95 over all live turns

# Averages a suite must ALSO reach to pass (starting values: calibrate them after your first real run).
METRIC_TARGETS: dict[str, dict[str, float]] = {
    "rag_metrics": {"mrr": 0.70, "ndcg@4": 0.70, "recall@4": 0.60},
    "tool_args": {"tool_selection": 0.90, "destination": 0.95, "dates": 0.90},
}

WEATHER_VALUE = re.compile(r"-?\d+(?:\.\d+)?\s*(°|degrees|%|mm|km/?h)", re.I)


def contains_all(text: str, words: list[str]) -> list[str]:
    """Return the expected words that are MISSING from text (case-insensitive)."""
    low = text.lower()
    return [w for w in words if w.lower() not in low]


def has_weather_values(text: str) -> bool:
    return bool(WEATHER_VALUE.search(text))


def p95(values: list[float]) -> float:
    """95th percentile (nearest-rank)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def suite_summary(name: str, results: list[dict]) -> dict:
    """results: [{"id": ..., "runs": [{"ok", "detail", "metrics", "signature"}, ...]}] -> score block.
    With one run per case this is the classic pass rate. With repeated runs (--repeats N):
      score            = share of ALL runs that passed (pass@1, averaged)
      all_runs_pass    = share of cases that passed in EVERY run (pass^N: how reliable, not just how good)
      consistent       = share of cases with the same outcome in every run
      convergence      = share of cases whose tool calls/args were identical in every run
      flaky            = cases that passed in some runs and failed in others"""
    target = SUITES[name][0]
    runs = [run for r in results for run in r["runs"]]
    ratio = sum(run["ok"] for run in runs) / len(runs) if runs else 0.0
    metrics: dict[str, list[float]] = {}
    for run in runs:
        for key, value in (run.get("metrics") or {}).items():
            metrics.setdefault(key, []).append(float(value))
    averages = {key: round(sum(v) / len(v), 3) for key, v in metrics.items()}
    missed = {key: {"value": averages.get(key, 0.0), "target": goal}
              for key, goal in METRIC_TARGETS.get(name, {}).items() if averages.get(key, 0.0) < goal - 1e-9}
    block = {"cases": len(results), "passed": sum(all(run["ok"] for run in r["runs"]) for r in results),
             "score": round(ratio, 3), "target": round(target, 3),
             # compare the exact ratio (2/3 must pass a 2/3 target); round only for display
             "pass": bool(results) and ratio >= target - 1e-9 and not missed,
             "metrics": averages, "metric_targets_missed": missed,
             "failures": [{"id": r["id"], "detail": next(run["detail"] for run in r["runs"] if not run["ok"])}
                          for r in results if not all(run["ok"] for run in r["runs"])]}
    repeats = max((len(r["runs"]) for r in results), default=1)
    if repeats > 1:
        same_outcome = [len({run["ok"] for run in r["runs"]}) == 1 for r in results]
        signed = [r for r in results if all(run.get("signature") is not None for run in r["runs"])]
        block["stability"] = {
            "repeats": repeats,
            "all_runs_pass": round(sum(all(run["ok"] for run in r["runs"]) for r in results) / len(results), 3),
            "consistent": round(sum(same_outcome) / len(results), 3),
            "convergence": round(sum(len({run["signature"] for run in r["runs"]}) == 1 for r in signed)
                                 / len(signed), 3) if signed else None,
            "flaky": [r["id"] for r, same in zip(results, same_outcome) if not same]}
    return block


# ----------------------------------------------------------------------------- RAG ranking metrics
# ranked: ref ids of the retrieved chunks, best first (a long rule can appear twice: one per chunk).
# relevant: graded labels {ref_id: grade}; 2 = answers the question, 1 = useful supporting context.
def hit_at_k(ranked: list[str], relevant: dict[str, int], k: int) -> float:
    """1 if a chunk that ANSWERS the question (grade 2) is in the top k, else 0."""
    return float(any(relevant.get(r, 0) >= 2 for r in ranked[:k]))


def precision_at_k(ranked: list[str], relevant: dict[str, int], k: int) -> float:
    """Share of the top-k chunks that are relevant (any grade)."""
    return sum(1 for r in ranked[:k] if relevant.get(r, 0) > 0) / k


def recall_at_k(ranked: list[str], relevant: dict[str, int], k: int) -> float:
    """Share of the relevant rules found in the top k (each rule counted once)."""
    found = {r for r in ranked[:k] if relevant.get(r, 0) > 0}
    return len(found) / len(relevant) if relevant else 0.0


def reciprocal_rank(ranked: list[str], relevant: dict[str, int]) -> float:
    """1 / position of the first relevant chunk (1.0 = first, 0.5 = second, ...); 0 if none."""
    for i, r in enumerate(ranked, start=1):
        if relevant.get(r, 0) > 0:
            return 1.0 / i
    return 0.0


def ndcg_at_k(ranked: list[str], relevant: dict[str, int], k: int) -> float:
    """Normalised discounted cumulative gain: graded relevance, higher positions count more.
    A rule's gain counts only at its FIRST position (a second chunk of the same rule adds nothing)."""
    seen: set[str] = set()
    dcg = 0.0
    for i, r in enumerate(ranked[:k]):
        grade = relevant.get(r, 0) if r not in seen else 0
        seen.add(r)
        dcg += (2 ** grade - 1) / math.log2(i + 2)
    ideal = sorted(relevant.values(), reverse=True)[:k]
    idcg = sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def context_relevance(ranked: list[str], similarities: list[float], relevant: dict[str, int], k: int,
                      floor: float) -> float:
    """Of the top-k chunks that pass the similarity floor (what Vera is actually allowed to answer
    from), the share that is relevant. 0 if nothing passes the floor."""
    kept = [r for r, s in zip(ranked[:k], similarities[:k]) if s >= floor]
    return sum(1 for r in kept if relevant.get(r, 0) > 0) / len(kept) if kept else 0.0
