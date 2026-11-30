"""
test_vera_memory_and_length.py (M2) - with the fake LLM:
* memory: a turn the 3,000-token budget drops goes into the summary at once (with its tool digest),
  is never shown word for word again, and a failed summary is retried on the next turn;
* reply length: the word limits reach the prompts, an over-long reply is answered again once
  (stricter limit, citations re-checked), and the O4 cut ends at a full sentence.
"""
import pytest
from langchain_core.messages import SystemMessage

from app.chat import chat_service, context_builder, guardrails, session_manager
from app.rag import retriever
from app.schemas import ChatIntent
from tests.conftest import rows
from tests.test_vera_grounding import CHUNK, card, forecast

pytestmark = pytest.mark.usefixtures("vera_db")   # Vera fixtures: test DB, frozen today, fakes

POLICY_Q = "What is the meal limit per line?"
POLICY_A = "Meals over INR 1,500 need review [POL-6.2]."
ASK_DATES = "Which dates are you travelling to Pune?"


def text_of(call) -> str:
    """All message texts of one recorded model call."""
    messages, _ = call
    return "\n".join(str(m.content) for m in messages)


def history_of(call) -> str:
    """Only the history + current message of a call (everything except the system prompt)."""
    messages, _ = call
    return "\n".join(str(m.content) for m in messages if not isinstance(m, SystemMessage))


def session_row(sid) -> dict:
    return rows("SELECT summary, summarized_upto_turn FROM chat_sessions WHERE session_id = :s", s=sid)[0]


@pytest.fixture
def small_budget(monkeypatch):
    """A tiny history budget, so the policy turn (its full tool JSON) no longer fits the history.
    Policy search returns one fixed chunk; only the meal question counts as a policy question."""
    monkeypatch.setattr(context_builder, "HISTORY_TOKEN_BUDGET", 40)
    monkeypatch.setattr(retriever, "top_chunks", lambda q, top_k=None: [CHUNK])
    monkeypatch.setattr(retriever, "best_similarity", lambda q: 0.9 if "meal" in q.lower() else 0.0)
    return monkeypatch


# ----------------------------------------------------------------------------- memory
def test_turn_dropped_by_the_budget_goes_to_the_summary_and_never_comes_back(employee, fake_llm, small_budget):
    model = fake_llm("", POLICY_A,                   # turn 1: policy round 1 (no tool call), answer
                     "SUMMARY-ONE", ASK_DATES,       # turn 2: summary of turn 1 first, then the reply
                     ASK_DATES)                      # turn 3
    sid = session_manager.open_session(employee).session_id
    chat_service.handle_message(employee, sid, POLICY_Q, "r", "c")
    chat_service.handle_message(employee, sid, "Weather in Pune?", "r", "c")

    # turn 2: turn 1 did not fit the history, so it was summarised right away (not at turn 10)
    summary_call = text_of(model.calls[2])
    assert "Employee: What is the meal limit per line?" in summary_call and "[POL-6.2]" in summary_call
    assert "search_expense_policy: retrieved POL-6.2" in summary_call          # tool digest is in the input
    assert "at most 200 words" in summary_call
    assert session_row(sid) == {"summary": "SUMMARY-ONE", "summarized_upto_turn": 1}
    assert "SUMMARY-ONE" in text_of(model.calls[3]) and "meal limit" not in history_of(model.calls[3])

    # turn 3 with a big budget again: turn 1 would fit now, but it is in the summary, so it stays out
    small_budget.setattr(context_builder, "HISTORY_TOKEN_BUDGET", 3000)
    chat_service.handle_message(employee, sid, "Weather in Pune next week?", "r", "c")
    assert len(model.calls) == 5                                               # no new summary call
    assert "meal limit" not in history_of(model.calls[4]) and "Weather in Pune?" in history_of(model.calls[4])


def test_failed_summary_is_retried_on_the_next_turn(employee, fake_llm, small_budget):
    model = fake_llm("", POLICY_A,                   # turn 1
                     Exception("down"), ASK_DATES,   # turn 2: the summary call fails, the reply still comes
                     "SUMMARY-ONE", ASK_DATES)       # turn 3: the summary is tried again
    sid = session_manager.open_session(employee).session_id
    chat_service.handle_message(employee, sid, POLICY_Q, "r", "c")
    reply = chat_service.handle_message(employee, sid, "Weather in Pune?", "r", "c")
    assert reply.reply == ASK_DATES
    assert session_row(sid) == {"summary": None, "summarized_upto_turn": 0}   # nothing marked as summarised

    chat_service.handle_message(employee, sid, "Weather in Pune next week?", "r", "c")
    assert "Employee: What is the meal limit per line?" in text_of(model.calls[4])
    assert session_row(sid) == {"summary": "SUMMARY-ONE", "summarized_upto_turn": 1}


# ----------------------------------------------------------------------------- reply length
def test_policy_answer_asks_for_at_most_200_words(employee, fake_llm, policy_index):
    model = fake_llm("", POLICY_A)
    sid = session_manager.open_session(employee).session_id
    chat_service.handle_message(employee, sid, POLICY_Q, "r", "c")
    assert "Keep it under 200 words." in str(model.calls[1][0][-1].content)


def test_over_long_reply_is_answered_again_shorter(employee, fake_llm, policy_index):
    long_answer = (POLICY_A + " ") * 50                                         # ~2,250 characters
    model = fake_llm("", long_answer, POLICY_A)
    sid = session_manager.open_session(employee).session_id
    reply = chat_service.handle_message(employee, sid, POLICY_Q, "r", "c")
    assert reply.reply == POLICY_A and [c.ref_id for c in reply.citations] == ["POL-6.2"]
    assert "Keep it under 150 words." in str(model.calls[2][0][-1].content)    # 3/4 of the 200 it ignored
    reasons = rows("SELECT guardrail_reasons FROM chat_conversations")[0]["guardrail_reasons"]
    assert "output:length_regenerated" in reasons and "output:trimmed" not in reasons


def test_retry_that_is_not_shorter_keeps_the_first_answer_cut_at_a_sentence(employee, fake_llm, policy_index):
    long_answer = (POLICY_A + " ") * 50
    fake_llm("", long_answer, long_answer)
    sid = session_manager.open_session(employee).session_id
    reply = chat_service.handle_message(employee, sid, POLICY_Q, "r", "c")
    assert len(reply.reply) <= guardrails.MAX_REPLY_CHARS and reply.reply.endswith("[POL-6.2].")
    reasons = rows("SELECT guardrail_reasons FROM chat_conversations")[0]["guardrail_reasons"]
    assert "output:trimmed" in reasons and "output:length_regenerated" not in reasons
    assert [c.ref_id for c in reply.citations] == ["POL-6.2"]


def test_o4_cut_ends_at_a_full_sentence_or_line():
    text = "This sentence has exactly forty-one chars. " * 60                    # ~2,580 characters
    safe, reasons = guardrails.check_output(text)
    assert len(safe) <= guardrails.MAX_REPLY_CHARS and safe.endswith("chars.") and reasons == ["output:trimmed"]
    assert guardrails.cut_at_sentence("Tips:\n• first tip\n• second tip", 22) == "Tips:\n• first tip"


@pytest.mark.parametrize("short, sentences, max_chars", [(False, "up to 4", 800), (True, "2 or 3", 600)])
def test_single_city_weather_limits(fake_llm, short, sentences, max_chars):
    model = fake_llm(card("Rain likely (70%), 19.4 °C to 27.8 °C."))
    chat_service._weather_card(forecast(), "Weather?", None, chat_service.Outcome(intent=ChatIntent.WEATHER), short)
    prompt = str(model.calls[0][0][0].content)
    assert f"weather_summary: {sentences} short" in prompt and f"Max {max_chars} characters" in prompt


@pytest.mark.parametrize("places, max_chars", [(2, 400), (3, 280), (4, 220)])
def test_trip_weather_gives_each_place_more_room_when_there_are_fewer(fake_llm, places, max_chars):
    model = fake_llm("{}", "{}")                                               # invalid JSON: we only read the prompt
    chat_service._trip_text([forecast()] * places, None, chat_service.Outcome(intent=ChatIntent.WEATHER))
    assert f"Max {max_chars} characters each" in str(model.calls[0][0][0].content)


def test_both_schema_copies_are_identical():
    from pathlib import Path
    backend = Path(__file__).resolve().parents[1]
    assert (backend / "app/schemas.py").read_bytes() == (backend / "TravelDesk_v3_schema/schemas.py").read_bytes()
