"""
test_evals_added.py (M2) - the added eval code is itself correct:
* RAG ranking metrics against hand-calculated values;
* repeated-run stability (pass^N, consistency, convergence, flaky cases);
* tool_args, trajectory and long_memory suites end to end with the scripted fake LLM
  (the real model is only used when you run the evals on your laptop).
"""
from datetime import timedelta

import pytest

from app.rag import retriever
from evals import metrics as m
from evals import run_evals as ev
from tests.conftest import TODAY, tool_call
from tests.test_vera_grounding import card

RANKED = ["A", "B", "A", "C", "D"]                    # retrieved ref ids, best first ("A" has two chunks)
RELEVANT = {"A": 2, "C": 1, "E": 2}                   # E is relevant but was never retrieved


# ----------------------------------------------------------------------------- RAG metrics (by hand)
def test_hit_precision_recall():
    assert m.hit_at_k(RANKED, RELEVANT, 4) == 1.0                       # A (grade 2) is in the top 4
    assert m.hit_at_k(["B", "C"], RELEVANT, 4) == 0.0                   # only a grade-1 chunk: no answer hit
    assert m.precision_at_k(RANKED, RELEVANT, 4) == 0.75                # A, A, C of A, B, A, C
    assert m.recall_at_k(RANKED, RELEVANT, 4) == pytest.approx(2 / 3)   # A and C found, E missed


def test_reciprocal_rank():
    assert m.reciprocal_rank(RANKED, RELEVANT) == 1.0
    assert m.reciprocal_rank(["B", "D", "C"], RELEVANT) == pytest.approx(1 / 3)
    assert m.reciprocal_rank(["B", "D"], RELEVANT) == 0.0


def test_ndcg_counts_a_rule_once_and_uses_grades():
    # DCG  = (2^2-1)/log2(2) + 0 + 0 (A again) + (2^1-1)/log2(5) = 3 + 0.4307
    # IDCG = 3/log2(2) + 3/log2(3) + 1/log2(4)                    = 3 + 1.8928 + 0.5
    assert m.ndcg_at_k(RANKED, RELEVANT, 4) == pytest.approx(3.4307 / 5.3928, abs=1e-3)
    assert m.ndcg_at_k(["A", "E", "C"], RELEVANT, 4) == pytest.approx(1.0)   # the ideal order


def test_context_relevance_only_looks_at_chunks_above_the_floor():
    assert m.context_relevance(RANKED, [0.8, 0.3, 0.5, 0.4], RELEVANT, 4, 0.35) == 1.0    # B is below the floor
    assert m.context_relevance(RANKED, [0.8, 0.6, 0.5, 0.4], RELEVANT, 4, 0.35) == 0.75
    assert m.context_relevance(RANKED, [0.1, 0.1, 0.1, 0.1], RELEVANT, 4, 0.35) == 0.0


# ----------------------------------------------------------------------------- repeated runs
def test_stability_over_repeated_runs():
    def run(ok, sig, dates=1.0):
        return {"ok": ok, "detail": "x", "metrics": {"tool_selection": 1.0, "destination": 1.0, "dates": dates},
                "signature": sig}
    results = [{"id": "steady", "runs": [run(True, "a"), run(True, "a"), run(True, "a")]},
               {"id": "flaky", "runs": [run(True, "a"), run(False, "b", 0.0), run(True, "a")]},
               {"id": "broken", "runs": [run(False, "c", 0.0)] * 3}]
    s = m.suite_summary("tool_args", results)
    assert s["score"] == pytest.approx(5 / 9, abs=1e-3) and s["passed"] == 1
    assert s["stability"] == {"repeats": 3, "all_runs_pass": 0.333, "consistent": 0.667,
                              "convergence": 0.667, "flaky": ["flaky"]}
    assert s["metrics"]["dates"] == pytest.approx(5 / 9, abs=1e-3)
    assert "dates" in s["metric_targets_missed"] and s["pass"] is False


def test_render_keeps_cases_inside_the_forecast_window(vera_db):          # vera_db freezes today
    later = TODAY + timedelta(days=5)
    assert ev.render("Pune {d5}") == f"Pune {later.day} {later:%b}"
    assert ev.render("the {o5}").endswith(("st", "nd", "rd", "th"))
    assert ev.expected_day("d5") == later.isoformat()


# ----------------------------------------------------------------------------- suites with the fake LLM
@pytest.fixture
def evals_ready(monkeypatch, vera_db):
    monkeypatch.setattr(ev, "LIVE_PAUSE_SECONDS", 0)
    monkeypatch.setattr(retriever, "best_similarity", lambda q: 0.0)     # weather questions stay WEATHER


def weather_call(destination, start, end):
    return tool_call("get_weather_forecast", {"destination": destination, "start_date": ev.expected_day(start),
                                              "end_date": ev.expected_day(end)})


CARD = card("Rain likely (70%), 19.4 °C to 27.8 °C.")
PUNE_CASE = {"id": "t", "message": "What will the weather be in Pune from {d3} to {d6}?",
             "expected_calls": [{"tool": "get_weather_forecast", "destination": "Pune", "start": "d3", "end": "d6"}]}


def test_tool_args_right_and_wrong_dates(employee, fake_llm, weather_api, evals_ready):
    fake_llm(weather_call("Pune", "d3", "d6"), CARD)
    ok, detail, info = ev.s_tool_args(PUNE_CASE, True)
    assert ok and info["metrics"] == {"tool_selection": 1.0, "destination": 1.0, "dates": 1.0}

    fake_llm(weather_call("Pune", "d3", "d7"), CARD)                    # end date one day off
    ok, detail, info = ev.s_tool_args(PUNE_CASE, True)
    assert not ok and info["metrics"]["destination"] == 1.0 and info["metrics"]["dates"] == 0.0


def test_trajectory_reads_tools_and_llm_calls_from_the_logs(employee, fake_llm, weather_api, evals_ready):
    fake_llm(weather_call("Pune", "d3", "d6"), CARD)
    case = {"id": "t", "message": PUNE_CASE["message"], "expected_tools": ["get_weather_forecast"],
            "match": "exact", "max_llm_calls": 3, "max_tool_calls": 1}
    ok, detail, info = ev.s_trajectory(case, True)
    assert ok, detail
    assert info["metrics"]["llm_calls"] == 2 and info["metrics"]["tool_calls"] == 1          # round 1 + card
    assert info["metrics"]["redundant_calls"] == 0 and info["metrics"]["model_chose_tools"] == 1.0


def test_long_memory_fact_pushed_out_by_the_budget_is_answered_from_the_summary(
        employee, fake_llm, weather_api, policy_index, evals_ready):
    case = {"id": "lm", "fillers": 7, "filler_size": "long",
            "facts": [{"name": "pune_meeting", "at": 2, "human": "My client meeting is in Pune on {d4}.",
                       "ai": "Got it: client meeting in Pune on {d4}."}],
            "question": "What will the weather be on the day of my client meeting?",
            "expect": {"tool_calls": [{"tool": "get_weather_forecast", "destination": "Pune",
                                       "start": "d4", "end": "d4"}]},
            "fact_should_be": {"pune_meeting": "summary"}, "summary_must_contain": ["Pune"]}
    model = fake_llm("The employee has a client meeting in Pune and asked about policy rules.",   # summary call
                     weather_call("Pune", "d4", "d4"), CARD)
    ok, detail, info = ev.s_long_memory(case, True)
    assert ok, detail
    assert "client meeting is in Pune" in str(model.calls[0][0][0].content)       # turn 2 went into the summary
    # each long turn is ~619 estimated tokens (18 question + 601 answer): 5 = ~3,095 > 3,000, so only the
    # newest 4 (turns 5-8) stay word for word and turns 1-4 (with the fact at turn 2) are summarised
    assert info["metrics"]["summarized_upto"] == 4 and info["metrics"]["history_turns"] == 4
    assert info["metrics"]["history_tokens_est"] <= 3000 and info["metrics"]["summary_calls"] == 1


def test_long_memory_flags_a_fact_in_the_wrong_place(employee, fake_llm, weather_api, policy_index, evals_ready):
    case = {"id": "lm", "fillers": 3, "filler_size": "short",
            "facts": [{"name": "trip", "at": 4, "human": "Trip to Pune on {d4}.", "ai": "Noted."}],
            "question": "Weather for my trip?",
            "expect": {"tool_calls": [{"tool": "get_weather_forecast", "destination": "Pune",
                                       "start": "d4", "end": "d4"}]},
            "fact_should_be": {"trip": "summary"}}                       # wrong on purpose: it is recent
    fake_llm(weather_call("Pune", "d4", "d4"), CARD)
    ok, detail, info = ev.s_long_memory(case, True)
    assert not ok and "should be in the summary" in detail
    assert info["metrics"]["answer_ok"] == 1.0 and info["metrics"]["memory_ok"] == 0.0
