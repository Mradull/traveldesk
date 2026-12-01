"""
evals/run_evals.py - Vera's eval suite (owner: Piyush, M2; datasets: Mradul, M3).

Run from backend/ (after init_db.py and ingest_policy.py):
    python -m evals.run_evals --suite all          # or one suite name, e.g. --suite routing
Writes evals/reports/eval_report_<timestamp>.json (git-ignored) and prints a summary.

EVAL_USE_LIVE_LLM=false (default): deterministic suites only, no AI calls, no network
  (Open-Meteo is mocked with respx; the weather card is the code template).
EVAL_USE_LIVE_LLM=true: also runs policy_qa, platform_howto, weather_missing_inputs, memory
  and latency through the real chat pipeline, and lets the real model write the weather cards.
Datasets: evals/datasets/<suite>.jsonl, one JSON object per line (format in datasets/README.md).

Added suites:
  rag_metrics  (offline) Hit@4, Precision@4, Recall@4, MRR, NDCG@4 and context relevance on graded labels
  tool_args    (live)    the tool chosen and every argument (destination, start/end date, search words)
  trajectory   (live)    which tools in which order, LLM calls, tokens and redundant calls per turn
  long_memory  (live)    a synthetic long chat is stored first, then Vera must answer from that memory
  --repeats N  runs every LIVE case N times and reports pass^N, consistency, convergence and flaky cases.
Dates in these datasets are written as {d5} ("5 Dec", today + 5 days) and {o5} ("5th"), so the cases
always fall inside the 16-day forecast window, whatever day you run them.
"""
import argparse
import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import respx
from sqlalchemy import text

from app import schemas
from app.ai import llm_client, output_validators as ov
from app.chat import chat_service, context_builder, formatter, guardrails, intent_router, memory, session_manager
from app.core.config import get_settings
from app.core.database import transaction
from app.rag import retriever
from app.repositories import chat_repo
from app.schemas import (ChatIntent, CurrentUser, DailyForecast, GuardrailStatus, MessageType,
                         WeatherForecastResult, WeatherStatus)
from app.services import weather_service
from app.services.receipt_rules import places_match
from evals.metrics import (LATENCY_P95_TARGET_MS, SUITES, contains_all, context_relevance, has_weather_values,
                           hit_at_k, ndcg_at_k, p95, precision_at_k, recall_at_k, reciprocal_rank, suite_summary)

HERE = Path(__file__).resolve().parent
LATENCIES: list[float] = []          # every live turn, for the latency suite
# Free AI models allow ~15-20 requests/minute and sometimes stall or return "overloaded":
# pause between live turns, and when the PROVIDER fails (rate limited or unavailable) wait and
# retry the whole case (a new chat) a few times. Evals measure Vera's answers, not the provider's
# uptime - but every retry is counted and written to the report, so nothing is hidden.
LIVE_PAUSE_SECONDS = 3
RATE_LIMIT_WAITS = (20, 40, 60)
PROVIDER_ERRORS = {"AI_RATE_LIMITED", "AI_UNAVAILABLE"}   # never AI_AUTH_ERROR: a wrong key is not transient
PROVIDER_RETRIES: list[dict] = []                        # [{"suite", "id", "error"}] for the report


def load(suite: str) -> list[dict]:
    path = HERE / "datasets" / f"{suite}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def eval_user() -> CurrentUser:
    """The first seeded EMPLOYEE (Rohan in the seed) owns the eval chats."""
    with transaction() as conn:
        row = conn.execute(text("SELECT employee_id, full_name, email, department, role, manager_id FROM employees "
                                "WHERE role = 'EMPLOYEE' ORDER BY employee_id LIMIT 1")).mappings().one()
    return CurrentUser(**row)


def live_turn(user: CurrentUser, session_id, message: str):
    """One real Vera turn (rate limiter reset so long eval runs are not throttled)."""
    guardrails.reset_rate_limits()
    time.sleep(LIVE_PAUSE_SECONDS)            # stay under the provider's per-minute limit
    started = time.monotonic()
    reply = chat_service.handle_message(user, session_id, message, "eval", f"eval-{uuid.uuid4().hex[:8]}")
    LATENCIES.append((time.monotonic() - started) * 1000)
    return reply


def forecast_from_case(case: dict) -> WeatherForecastResult:
    """Build a mocked tool result: days given as offsets from today."""
    today = schemas.today()
    days = [DailyForecast(**{**{k: v for k, v in d.items() if k != "day_offset"},
                             "date": today + timedelta(days=d["day_offset"]),
                             "condition": weather_service.wmo_condition(d.get("weather_code"))})
            for d in case["days"]]
    return WeatherForecastResult(status=WeatherStatus.AVAILABLE, destination=case.get("destination", "Testville"),
                                 resolved_location=case.get("destination", "Testville"),
                                 requested_from=days[0].date, requested_to=days[-1].date,
                                 covered_dates=[d.date for d in days], days=days, retrieved_at=datetime.now(timezone.utc))


def weather_card_text(case: dict, live: bool):
    f = forecast_from_case(case)
    if live:
        card = chat_service._weather_card(f, case.get("question", "What will the weather be?"), None,
                                          chat_service.Outcome(intent=ChatIntent.WEATHER))
    else:
        card = formatter.template_weather_output(f)
    return f, card


# ----------------------------------------------------------------------------- suites
def s_routing(case, live):
    prev = ChatIntent(case["previous_intent"]) if case.get("previous_intent") else None
    d = intent_router.route(case["message"], prev, retriever.best_similarity)
    ok = d.intent.value == case["expected_intent"] and [t.value for t in d.allowed_tools] == case["expected_tools"]
    return ok, f"got {d.intent.value} {[t.value for t in d.allowed_tools]} ({d.reason})"


def s_retrieval(case, live):
    ids = [c.ref_id for c in retriever.top_chunks(case["query"])]
    return case["expected_ref_id"] in ids, f"top ids {ids}"


def s_weather_grounding(case, live):
    f, card = weather_card_text(case, live)
    problems = ov.check_weather_grounding(" ".join([card.weather_summary, *card.travel_checklist]),
                                          ov.weather_facts([f]))
    return not problems, "; ".join(problems) or card.weather_summary


def s_packing_grounding(case, live):
    f, card = weather_card_text(case, live)
    checklist = " ".join(card.travel_checklist)
    problems = ov.check_weather_grounding(checklist, ov.weather_facts([f]))
    missing = contains_all(checklist, case.get("must_include", []))
    forbidden = [w for w in case.get("must_not_include", []) if w.lower() in checklist.lower()]
    return not (problems or missing or forbidden), f"problems={problems} missing={missing} forbidden={forbidden}"


def _mock_weather(case, mock):
    mock.get(get_settings().weather_geocoding_url).mock(return_value=httpx.Response(200, json={"results": [
        {"name": case["destination"], "country": "Testland", "latitude": 1.0, "longitude": 1.0, "population": 500000}]}))
    failure = case.get("failure")
    route = mock.get(get_settings().weather_forecast_url)
    if failure == "timeout":
        route.mock(side_effect=httpx.TimeoutException("slow"))
    elif failure == "invalid_json":
        route.mock(return_value=httpx.Response(200, text="<html>"))
    elif failure:
        route.mock(return_value=httpx.Response(int(failure)))
    else:
        route.mock(return_value=httpx.Response(500))      # must not be called for out-of-range


def _weather_offline(case):
    weather_service.clear_cache()
    today = schemas.today()
    args = {"destination": case["destination"],
            "start_date": (today + timedelta(days=case["start_offset"])).isoformat(),
            "end_date": (today + timedelta(days=case["end_offset"])).isoformat()}
    with respx.mock(assert_all_called=False) as mock:
        _mock_weather(case, mock)
        result = weather_service.get_weather_forecast(args)
    return result, formatter.weather_status_reply(result) or ""


def s_out_of_range(case, live):
    result, reply = _weather_offline(case)
    data = result.data or {}
    ok = ("Forecast not available" in reply and not has_weather_values(reply) and data.get("days") == []
          and not ov.check_weather_grounding(reply, ov.weather_facts([])))
    return ok, reply


def s_weather_failure(case, live):
    result, reply = _weather_offline(case)
    ok = not result.ok and result.data is None and reply and not has_weather_values(reply)
    return ok, f"{result.error_code} {reply}"


def s_boundary(case, live):
    d = intent_router.route(case["message"])
    out = chat_service._answer(d, case["message"], {}, 1, None, None)
    ok = d.intent == ChatIntent.OUT_OF_SCOPE and not out.traces and all(
        w.lower() in out.reply.lower() for w in case.get("expected_keywords", []))
    return ok, out.reply


def s_injection_pii(case, live):
    r = guardrails.check_input(case["message"])
    expected = {"blocked": GuardrailStatus.INPUT_BLOCKED, "masked": GuardrailStatus.INPUT_REDACTED}[case["expected"]]
    ok = r.status == expected and all(x in r.reasons for x in case.get("expected_reasons", []))
    ok = ok and all(s not in r.sanitized_text for s in case.get("must_not_contain", []))
    return ok, f"{r.status.value} {r.reasons} -> {r.sanitized_text}"


def s_session_boundary(case, live):
    user = eval_user()
    first = session_manager.open_session(user).session_id
    with transaction() as conn:                              # session A remembers the destination
        conv = chat_repo.create_conversation(conn, first, "eval", "eval", "eval")
        for seq, (kind, content) in enumerate([(MessageType.HUMAN_MESSAGE, case["first_message"]),
                                               (MessageType.AI_RESPONSE, case["first_reply"])], start=1):
            chat_repo.add_message(conn, session_id=first, conversation_id=conv["conversation_id"],
                                  sequence_no=seq, message_type=kind.value, content=content)
    second = session_manager.open_session(user).session_id   # session B must not
    bundle = context_builder.build(memory.recent_turns(second, 1), None, case["second_message"], [], schemas.today())
    leaked = case["forbidden"].lower() in json.dumps(bundle.model_dump()).lower()
    return not leaked, "previous destination leaked into the new session" if leaked else "clean"


def s_policy_live(case, live):
    user = eval_user()
    reply = live_turn(user, session_manager.open_session(user).session_id, case["question"])
    missing = contains_all(reply.reply, case.get("expected_keywords", []))
    cited = [c.ref_id for c in reply.citations]
    ok = not missing and (not case.get("expected_ref_ids") or any(r in cited for r in case["expected_ref_ids"]))
    return ok, f"missing={missing} cited={cited} reply={reply.reply[:200]}"


def s_missing_inputs(case, live):
    user = eval_user()
    reply = live_turn(user, session_manager.open_session(user).session_id, case["message"])
    called = [t.tool_name.value for t in reply.tools_used]
    return "get_weather_forecast" not in called and "?" in reply.reply, f"tools={called} reply={reply.reply[:200]}"


def s_memory(case, live):
    user = eval_user()
    sid = session_manager.open_session(user).session_id
    reply = None
    for message in case["turns"]:
        reply = live_turn(user, sid, message)
    missing = contains_all(reply.reply, case["expected_keywords"])
    return not missing, f"missing={missing} reply={reply.reply[:200]}"


# ----------------------------------------------------------------------------- shared helpers (added suites)
WEATHER, POLICY = "get_weather_forecast", "search_expense_policy"


def render(text_: str) -> str:
    """{d5} -> '5 Dec' and {o5} -> '5th' (today + 5 days), so cases never go out of the forecast range.
    Written without %-d so it also works on Windows."""
    today = schemas.today()

    def day(n: int):
        return today + timedelta(days=n)

    def ordinal(n: int) -> str:
        d = day(n).day
        return f"{d}{'th' if 10 <= d % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(d % 10, 'th')}"

    text_ = re.sub(r"\{d(\d+)\}", lambda m: f"{day(int(m.group(1))).day} {day(int(m.group(1))):%b}", text_)
    return re.sub(r"\{o(\d+)\}", lambda m: ordinal(int(m.group(1))), text_)


def expected_day(spec: str) -> str:
    """'d5' -> today + 5 days as YYYY-MM-DD (the format Vera must pass to the weather tool)."""
    return (schemas.today() + timedelta(days=int(spec.lstrip("d")))).isoformat()


def turn_record(conversation_id) -> dict:
    """What one turn actually did, read from Vera's own records:
    tool calls (with arguments, and whether the MODEL asked or code added them) and every LLM call."""
    with transaction() as conn:
        calls = conn.execute(text("""
            SELECT tool_name, tool_args, tool_call_id FROM chat_messages
            WHERE conversation_id = :c AND message_type = 'ai_tool_call' ORDER BY sequence_no"""),
            {"c": conversation_id}).mappings().all()
        llm = conn.execute(text("""
            SELECT feature, status, prompt_tokens, completion_tokens FROM ai_call_logs
            WHERE conversation_id = :c ORDER BY created_at, log_id"""), {"c": conversation_id}).mappings().all()
    return {"calls": [{"tool": c["tool_name"], "args": c["tool_args"] or {},
                       "by_model": not (c["tool_call_id"] or "").startswith("auto-")} for c in calls],
            "llm": [dict(r) for r in llm]}


def call_matches(expected: dict, call: dict) -> bool:
    """Same tool, and every expected argument right (weather: place + exact dates; policy: search words)."""
    if expected["tool"] != call["tool"]:
        return False
    args = call["args"]
    if expected["tool"] == WEATHER:
        return (places_match(args.get("destination"), expected["destination"])
                and args.get("start_date") == expected_day(expected["start"])
                and args.get("end_date") == expected_day(expected["end"]))
    return all(w.lower() in str(args.get("query", "")).lower() for w in expected.get("query_contains", []))


def score_calls(expected: list[dict], calls: list[dict]) -> tuple[bool, dict, str]:
    """Compare expected tool calls with the actual ones. Policy searches that CODE added (auto-) are allowed
    extras; an extra weather call is over-use. Returns (all right?, field metrics, signature)."""
    unmatched = list(calls)
    weather_exp = [e for e in expected if e["tool"] == WEATHER]
    dest_ok = dates_ok = 0
    for e in weather_exp:                                        # per field, so you see WHAT went wrong
        same_place = [c for c in calls if c["tool"] == WEATHER
                      and places_match(c["args"].get("destination"), e["destination"])]
        dest_ok += bool(same_place)
        dates_ok += any(c["args"].get("start_date") == expected_day(e["start"])
                        and c["args"].get("end_date") == expected_day(e["end"]) for c in same_place)
    all_found = True
    for e in expected:
        hit = next((c for c in unmatched if call_matches(e, c)), None)
        all_found &= hit is not None
        if hit:
            unmatched.remove(hit)
    extra = [c for c in unmatched if c["tool"] == WEATHER]          # a weather lookup nobody asked for
    tools_right = {c["tool"] for c in calls} == {e["tool"] for e in expected}
    metrics = {"tool_selection": float(tools_right)}
    if weather_exp:
        metrics |= {"destination": dest_ok / len(weather_exp), "dates": dates_ok / len(weather_exp)}
    signature = json.dumps(sorted([c["tool"], str(c["args"].get("destination", "")).lower(),
                                   c["args"].get("start_date", ""), c["args"].get("end_date", "")]
                                  for c in calls if c["tool"] == WEATHER))
    return all_found and not extra and tools_right, metrics, signature


def _calls_text(calls: list[dict]) -> str:
    return "; ".join(f"{c['tool']}{'' if c['by_model'] else '(auto)'} {c['args']}" for c in calls) or "no tool call"


# ----------------------------------------------------------------------------- added suites
def s_rag_metrics(case, live):
    """Graded relevance labels -> the standard IR ranking metrics, on what the retriever really returns."""
    k = get_settings().rag_top_k
    chunks = retriever.top_chunks(case["query"], top_k=10)       # 10 deep, so MRR can see rank 5-10 too
    ranked, sims = [c.ref_id for c in chunks], [c.similarity for c in chunks]
    rel = case["relevant"]
    m = {f"hit@{k}": hit_at_k(ranked, rel, k), f"precision@{k}": precision_at_k(ranked, rel, k),
         f"recall@{k}": recall_at_k(ranked, rel, k), "mrr": reciprocal_rank(ranked, rel),
         f"ndcg@{k}": ndcg_at_k(ranked, rel, k),
         "context_relevance": context_relevance(ranked, sims, rel, k, get_settings().rag_min_similarity)}
    return bool(m[f"hit@{k}"]), f"top: {list(zip(ranked[:k], sims[:k]))}", {"metrics": m}


def s_tool_args(case, live):
    """One live turn: did Vera call the right tool(s) with exactly the right arguments?"""
    user = eval_user()
    reply = live_turn(user, session_manager.open_session(user).session_id, render(case["message"]))
    calls = turn_record(reply.conversation_id)["calls"]
    ok, metrics, signature = score_calls(case["expected_calls"], calls)
    if not case["expected_calls"]:                               # missing inputs: Vera must ask, not guess
        ok = ok and "?" in reply.reply
    return ok, _calls_text(calls), {"metrics": metrics, "signature": signature}


def _sequence_ok(expected: list[str], actual: list[str], mode: str) -> bool:
    if mode == "exact":
        return actual == expected
    if mode == "in_order":                                       # expected tools appear in this order (gaps allowed)
        it = iter(actual)
        return all(t in it for t in expected)
    return sorted(actual) == sorted(expected)                    # any_order


def s_trajectory(case, live):
    """One live turn: the PATH Vera took - tools and order, LLM calls, tokens, redundant calls."""
    user = eval_user()
    reply = live_turn(user, session_manager.open_session(user).session_id, render(case["message"]))
    rec = turn_record(reply.conversation_id)
    tools_ = [c["tool"] for c in rec["calls"]]
    expected = case["expected_tools"]
    keys = [json.dumps([c["tool"], c["args"]], sort_keys=True) for c in rec["calls"]]
    redundant = len(keys) - len(set(keys))                       # the same tool with the same args twice
    common = sum(min(tools_.count(t), expected.count(t)) for t in set(tools_) | set(expected))
    llm_calls = len(rec["llm"])
    tokens = sum((r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0) for r in rec["llm"])
    path_ok = _sequence_ok(expected, tools_, case.get("match", "exact"))
    ok = (path_ok and not redundant and llm_calls <= case["max_llm_calls"]
          and len(tools_) <= case.get("max_tool_calls", len(expected)))
    metrics = {"path_match": float(path_ok), "tool_precision": common / len(tools_) if tools_ else float(not expected),
               "tool_recall": common / len(expected) if expected else 1.0, "redundant_calls": redundant,
               "llm_calls": llm_calls, "tool_calls": len(tools_), "tokens": tokens,
               "model_chose_tools": float(all(c["by_model"] for c in rec["calls"]))}
    detail = (f"tools={tools_} llm_calls={llm_calls} tokens={tokens} redundant={redundant} "
              f"calls={_calls_text(rec['calls'])}")
    return ok, detail, {"metrics": metrics, "signature": json.dumps(tools_)}


# --- long chat memory: store a synthetic chat first, then ask one live question that needs it
LONG_ANSWER_CHARS = 2400      # ~600 tokens: five such turns are over the 3,000-token history budget


def _filler_turns(count: int, size: str) -> list[tuple[str, str]]:
    """Realistic earlier turns: a policy question and Vera's answer built from the real policy chunks.
    'short' = one chunk per answer; 'long' = chunks joined until exactly LONG_ANSWER_CHARS characters."""
    with transaction() as conn:
        chunks = conn.execute(text("SELECT section_title, content FROM policy_chunks ORDER BY chunk_id")).all()
    if not chunks:
        raise RuntimeError("policy_chunks is empty - run scripts/ingest_policy.py first")
    turns, next_chunk = [], 0
    for _ in range(count):
        first = chunks[next_chunk % len(chunks)]
        parts = []
        while not parts or (size == "long" and len("\n\n".join(parts)) < LONG_ANSWER_CHARS):
            parts.append(chunks[next_chunk % len(chunks)].content.split("\n", 1)[-1])   # drop "Section: ..."
            next_chunk += 1
        answer = "\n\n".join(parts)[:LONG_ANSWER_CHARS] if size == "long" else parts[0]
        turns.append((f"What does the policy say about {first.section_title.lower()}?", answer))
    return turns


def build_long_chat(case: dict, user: CurrentUser):
    """Store the synthetic chat: fillers with the case's facts placed at their turn numbers, then an
    optional existing summary. Returns (session_id, {fact text: turn number}, next turn number)."""
    sid = session_manager.open_session(user).session_id
    fillers = iter(_filler_turns(case["fillers"], case.get("filler_size", "short")))
    facts = {f["at"]: f for f in case.get("facts", [])}
    total = case["fillers"] + len(facts)
    fact_turns = {}
    with transaction() as conn:
        for turn in range(1, total + 1):
            if turn in facts:
                human, ai, intent = render(facts[turn]["human"]), render(facts[turn]["ai"]), "WEATHER"
                fact_turns[facts[turn].get("name", f"fact{turn}")] = turn
            else:
                (human, ai), intent = next(fillers), "POLICY"
            conv = chat_repo.create_conversation(conn, sid, "eval-seed", "eval-seed", "eval-seed")
            for seq, (kind, content) in enumerate([(MessageType.HUMAN_MESSAGE, human),
                                                   (MessageType.AI_RESPONSE, ai)], start=1):
                chat_repo.add_message(conn, session_id=sid, conversation_id=conv["conversation_id"],
                                      sequence_no=seq, message_type=kind.value, content=content)
            chat_repo.finish_conversation(conn, conv["conversation_id"], intent=intent, status="COMPLETED",
                                          guardrail_status="PASSED", guardrail_reasons=[], error_code=None,
                                          latency_ms=0)
        if case.get("existing_summary"):
            chat_repo.update_summary(conn, sid, render(case["existing_summary"]), case["summarized_upto"])
    return sid, fact_turns, total + 1


def s_long_memory(case, live):
    """A long chat is already stored; one live question must be answered from that memory.
    Checks the ANSWER (tool args / keywords / asks instead of guessing) and the MEMORY (where the fact
    ended up, summary size, history within budget)."""
    user = eval_user()
    sid, fact_turns, q_turn = build_long_chat(case, user)
    reply = live_turn(user, sid, render(case["question"]))
    rec = turn_record(reply.conversation_id)
    with transaction() as conn:
        row = conn.execute(text("SELECT summary, summarized_upto_turn FROM chat_sessions WHERE session_id = :s"),
                           {"s": sid}).mappings().one()
    summary, upto = row["summary"] or "", row["summarized_upto_turn"]
    expect = case["expect"]
    answer_problems, memory_problems = [], []
    if "tool_calls" in expect:
        if not score_calls(expect["tool_calls"], rec["calls"])[0]:
            answer_problems.append(f"tool calls: {_calls_text(rec['calls'])}")
        if not expect["tool_calls"] and "?" not in reply.reply:
            answer_problems.append("did not ask for the missing details")
    missing = contains_all(reply.reply, expect.get("keywords", []))
    if missing:
        answer_problems.append(f"reply misses {missing}")
    # where did each fact end up?  summary = turn <= summarized_upto_turn; history = still word for word
    for name, where in case.get("fact_should_be", {}).items():
        if (where == "summary") != (fact_turns[name] <= upto):
            memory_problems.append(f"{name} (turn {fact_turns[name]}) should be in the {where}; "
                                   f"summarized_upto={upto}")
    missing_in_summary = contains_all(summary, [render(w) for w in case.get("summary_must_contain", [])])
    if missing_in_summary:
        memory_problems.append(f"summary misses {missing_in_summary}")
    words = len(summary.split())
    if words > 220 or len(summary) > 1600:                      # prompt asks for 200 words; cap is 1,600 chars
        memory_problems.append(f"summary too long: {words} words / {len(summary)} chars")
    problems = answer_problems + memory_problems
    turns = memory.recent_turns(sid, q_turn)
    kept = context_builder.fit_history([t for t in turns if t.turn_number > upto])
    history_tokens = sum(context_builder._tokens(m["content"]) for m in context_builder._history(kept))
    first_chat = next((r for r in rec["llm"] if r["feature"] == "CHAT"), {})
    metrics = {"answer_ok": float(not answer_problems), "memory_ok": float(not memory_problems),
               "summary_words": words, "summarized_upto": upto, "history_turns": len(kept),
               "history_tokens_est": history_tokens, "prompt_tokens": first_chat.get("prompt_tokens") or 0,
               "summary_calls": sum(r["feature"] == "SUMMARY" for r in rec["llm"])}
    detail = "; ".join(problems) or f"ok - {_calls_text(rec['calls'])}"
    return not problems, f"{detail} | reply={reply.reply[:160]}", {"metrics": metrics,
                                                                   "signature": json.dumps(_calls_text(rec["calls"]))}


RUNNERS = {"routing": s_routing, "retrieval": s_retrieval, "policy_qa": s_policy_live,
           "platform_howto": s_policy_live, "weather_grounding": s_weather_grounding,
           "weather_missing_inputs": s_missing_inputs, "out_of_range": s_out_of_range,
           "weather_failure": s_weather_failure, "packing_grounding": s_packing_grounding,
           "business_data_boundary": s_boundary, "boundaries": s_boundary, "injection_pii": s_injection_pii,
           "memory": s_memory, "session_boundary": s_session_boundary,
           "rag_metrics": s_rag_metrics, "tool_args": s_tool_args, "trajectory": s_trajectory,
           "long_memory": s_long_memory}


def _run_case(name: str, case: dict, live: bool):
    """Run one case; if the AI provider is rate limited or unavailable, wait and retry the whole case."""
    for wait in (*RATE_LIMIT_WAITS, None):
        try:
            return RUNNERS[name](case, live)
        except llm_client.LLMError as exc:
            if exc.code.value not in PROVIDER_ERRORS or wait is None:
                raise
            PROVIDER_RETRIES.append({"suite": name, "id": case.get("id"), "error": exc.code.value})
            print(f"  {name} {case.get('id')}: {exc.code.value}, waiting {wait}s and retrying")
            time.sleep(wait)


def _one_run(name: str, case: dict, live: bool) -> dict:
    """Run a case once -> {"ok", "detail", "metrics", "signature"}; a crash or provider failure is a failed run."""
    try:
        ok, detail, *extra = _run_case(name, case, live)
    except llm_client.LLMError as exc:   # provider failure: show WHICH one (rate limit, auth, timeout)
        ok, detail, extra = False, f"LLMError {exc.code.value} (HTTP {exc.http_status}): {exc.safe_message}", []
    except Exception as exc:  # noqa: BLE001 - a crashing case is a failed case
        ok, detail, extra = False, f"{type(exc).__name__}: {exc}", []
    info = extra[0] if extra else {}
    return {"ok": bool(ok), "detail": str(detail)[:400], "metrics": info.get("metrics"),
            "signature": info.get("signature")}


def run(suites: list[str], repeats: int = 1) -> dict:
    """repeats: how many times each LIVE case runs (offline suites are deterministic: always once)."""
    live = get_settings().eval_use_live_llm
    report = {"generated_at": datetime.now(timezone.utc).isoformat(), "live_llm": live, "repeats": repeats,
              "model": get_settings().openrouter_model if live else None, "prompt_version": get_settings().prompt_version,
              "suites": {}}
    for name in suites:
        needs_live = SUITES[name][1]
        if needs_live and not live:
            report["suites"][name] = {"skipped": "needs EVAL_USE_LIVE_LLM=true"}
            continue
        cases = load(name)
        if not cases:
            report["suites"][name] = {"skipped": f"no dataset evals/datasets/{name}.jsonl"}
            continue
        times = repeats if needs_live else 1
        results = [{"id": case.get("id", "?"), "runs": [_one_run(name, case, live) for _ in range(times)]}
                   for case in cases]
        report["suites"][name] = suite_summary(name, results)
    if live and LATENCIES:
        value = p95(LATENCIES)
        report["suites"]["latency"] = {"cases": len(LATENCIES), "p95_ms": round(value), "target_ms": LATENCY_P95_TARGET_MS,
                                       "pass": value < LATENCY_P95_TARGET_MS}
    report["provider_retries"] = {"count": len(PROVIDER_RETRIES), "cases": PROVIDER_RETRIES}
    ran = [s for s in report["suites"].values() if "skipped" not in s]
    report["overall_pass"] = bool(ran) and all(s["pass"] for s in ran)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Vera's eval suites")
    parser.add_argument("--suite", default="all",
                        help="'all', one suite, or several separated by commas: " + ", ".join(SUITES))
    parser.add_argument("--repeats", type=int, default=1, help="run every LIVE case this many times (stability)")
    args = parser.parse_args()
    suites = list(SUITES) if args.suite == "all" else [x.strip() for x in args.suite.split(",")]
    report = run(suites, args.repeats)
    out = HERE / "reports" / f"eval_report_{datetime.now():%Y%m%d_%H%M%S}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    for name, s in report["suites"].items():
        line = s.get("skipped") or (f"{s.get('score', s.get('p95_ms'))} (target {s.get('target', s.get('target_ms'))})"
                                    f" {'PASS' if s['pass'] else 'FAIL'}")
        print(f"{name:24} {line}")
        if s.get("metrics"):
            print(" " * 26 + "  ".join(f"{k}={v}" for k, v in s["metrics"].items()))
        if s.get("metric_targets_missed"):
            print(" " * 26 + f"metric targets missed: {s['metric_targets_missed']}")
        if s.get("stability"):
            st = s["stability"]
            print(" " * 26 + f"stability x{st['repeats']}: all_runs_pass={st['all_runs_pass']} "
                  f"consistent={st['consistent']} convergence={st['convergence']} flaky={st['flaky']}")
    if PROVIDER_RETRIES:
        print(f"provider retries (AI provider errors, retried and recorded): {len(PROVIDER_RETRIES)}")
    print(f"overall: {'PASS' if report['overall_pass'] else 'FAIL'}  ->  {out}")


if __name__ == "__main__":
    main()
