"""Regression coverage for submission-audit findings."""
import json
import sqlite3
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from clinic_inbox.__main__ import model_factory, printable_message, process_message, resume, run
from clinic_inbox.db import InvalidProposal, database
from clinic_inbox.fhir import Records
from clinic_inbox.graph import build_graph, config
from clinic_inbox.screen import warning_signs
from clinic_inbox.tools import make_tools
from reset_db import reset


class ToolOnlyModel:
    """A compatible chat endpoint with tool calls and no structured output."""

    def __init__(self, *calls):
        self.calls = list(calls)

    def with_structured_output(self, schema):
        raise NotImplementedError

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        calls, self.calls = self.calls, []
        return AIMessage(content="", tool_calls=[
            {"name": name, "args": args, "id": str(index)}
            for index, (name, args) in enumerate(calls)
        ])


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("INBOX_ROUTING_POLICY", "model_safety_merge")
    path = tmp_path / "clinic.db"
    reset(path)
    return path


def inbox(path, message_id="M001"):
    with database(path) as connection:
        return connection.execute(
            "SELECT * FROM messages WHERE message_id=?", (message_id,)
        ).fetchone()


def proposal_rows(path, message_id="M001"):
    with database(path) as connection:
        return connection.execute(
            "SELECT * FROM proposals WHERE message_id=? ORDER BY proposal_id", (message_id,)
        ).fetchall()


def test_configured_provider_id_passes_to_langchain(monkeypatch):
    monkeypatch.setattr(
        "clinic_inbox.__main__.init_chat_model", lambda model_id, **kwargs: (model_id, kwargs)
    )
    assert model_factory("google_genai:instructor-model")() == (
        "google_genai:instructor-model", {"temperature": 0},
    )


def test_review_renders_untrusted_terminal_control_characters_as_text():
    assert printable_message("Clinic\x1b[2J\nHelp") == "Clinic [2J Help"


def test_screen_does_not_treat_emphasis_or_uncertainty_as_denial():
    assert warning_signs("Not only do I have chest pain, I feel weak.") == ["chest"]
    assert warning_signs("I'm not sure if this is chest pain.") == ["chest"]
    assert warning_signs("I don't have chest pain.") == []


def test_drafts_cannot_invent_lab_status_or_reference_another_patient(db):
    tools = {tool.name: tool for tool in make_tools(db, Records(), "P05", "2026-11-06")}
    draft = tools["draft_reply"]
    assert "pending" in draft.invoke({"template": "lab_status", "record_id": "O03"})["text"]
    for invalid_id in ("O01", "imaginary-result"):
        with pytest.raises(InvalidProposal):
            draft.invoke({"template": "lab_status", "record_id": invalid_id})


def test_unsupported_structured_output_falls_back_to_scoped_tool_route(db, tmp_path):
    model = ToolOnlyModel(("route_to_staff", {"queue": "nurse"}))
    output = tmp_path / "result.jsonl"
    run(db, output, {"M001"}, "test:tool-only", lambda: model)
    row = json.loads(output.read_text(encoding="utf-8"))
    assert row["model"] == "test:tool-only"
    assert row["error"] is None
    assert row["proposals"][0]["queue"] == "nurse"


def test_unexpected_patient_argument_is_rejected_before_tool_reads(db, tmp_path):
    model = ToolOnlyModel(("get_appointments", {"patient_id": "P01"}))
    output = tmp_path / "result.jsonl"
    run(db, output, {"M001"}, "test:tool-only", lambda: model)
    row = json.loads(output.read_text(encoding="utf-8"))
    assert row["error"] == "ValueError"
    assert row["proposals"] == []
    assert inbox(db)["status"] == "error"


def test_malformed_appointment_call_sets_error_instead_of_recording_a_route(db, tmp_path):
    model = ToolOnlyModel(("route_to_staff", {"queue": "front_desk"}),
                          ("propose_appointment_change", {"action": "book"}))
    output = tmp_path / "result.jsonl"
    run(db, output, {"M001"}, "test:tool-only", lambda: model)
    assert json.loads(output.read_text(encoding="utf-8"))["error"] == "ValueError"
    assert inbox(db)["status"] == "error"
    assert proposal_rows(db) == []


def test_stale_inbox_listing_does_not_run_or_save_message_twice(db):
    message = inbox(db, "M026")
    with SqliteSaver.from_conn_string(str(db)) as saver:
        first = process_message(db, message, "offline", pytest.fail, Records(), saver)
        second = process_message(db, message, "offline", pytest.fail, Records(), saver)
    assert first["error"] is None and second is None
    assert len(proposal_rows(db, "M026")) == 2


def test_reset_build_failure_keeps_original_database(db, tmp_path):
    original = inbox(db)["text"]
    entries = json.loads(Path("data/messages_dev.json").read_text(encoding="utf-8"))
    invalid = tmp_path / "duplicates.json"
    invalid.write_text(json.dumps([entries[0], entries[0]]), encoding="utf-8")
    with pytest.raises(sqlite3.IntegrityError):
        reset(db, messages_path=invalid)
    assert inbox(db)["text"] == original


def test_review_recovers_saved_proposals_before_interrupt(db):
    message = inbox(db, "M026")
    with SqliteSaver.from_conn_string(str(db)) as saver:
        graph = build_graph(db, message, Records(), saver, pytest.fail)
        graph.invoke({"messages": [], "proposals": [], "tool_calls": 0}, config("M026"),
                     interrupt_before=["review"])
        route, reply = proposal_rows(db, "M026")
        with pytest.raises(ValueError, match="each current pending"):
            resume(db, saver, Records(), message, {
                "reviewer": "staff", "approve": [route["proposal_id"]], "reject": [],
            })
        resume(db, saver, Records(), message, {
            "reviewer": "staff", "approve": [route["proposal_id"]], "reject": [reply["proposal_id"]],
        })
    assert inbox(db, "M026")["status"] == "done"


@pytest.mark.parametrize("action", ["book", "cancel"])
def test_approved_booking_and_cancellation_update_calendar_atomically(db, tmp_path, action):
    args = {"slot_id": "S-PR1-1110-0900"} if action == "book" else {"appointment_id": "A05"}
    model = ToolOnlyModel(("route_to_staff", {"queue": "front_desk"}),
                          ("propose_appointment_change", dict(args, action=action)))
    run(db, tmp_path / "result.jsonl", {"M001"}, "test:tool-only", lambda: model)
    rows = proposal_rows(db)
    assert len(rows) == 2
    with database(db) as connection:
        old_slot = connection.execute("SELECT slot_id FROM appointments WHERE appointment_id='A05'").fetchone()[0]
        assert connection.execute("SELECT COUNT(*) FROM appointments").fetchone()[0] == 12
        assert connection.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    with SqliteSaver.from_conn_string(str(db)) as saver:
        resume(db, saver, Records(), inbox(db), {
            "reviewer": "staff", "approve": [row["proposal_id"] for row in rows], "reject": [],
        })
    with database(db) as connection:
        if action == "book":
            assert connection.execute("SELECT COUNT(*) FROM appointments").fetchone()[0] == 13
            slot_id, status = args["slot_id"], "busy"
        else:
            assert connection.execute("SELECT status FROM appointments WHERE appointment_id='A05'").fetchone()[0] == "cancelled"
            slot_id, status = old_slot, "free"
        assert connection.execute("SELECT status FROM slots WHERE slot_id=?", (slot_id,)).fetchone()[0] == status
        assert connection.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 2


def test_rejects_cancellation_of_appointment_moved_after_proposal(db, tmp_path):
    model = ToolOnlyModel(("route_to_staff", {"queue": "front_desk"}),
                          ("propose_appointment_change", {"action": "cancel", "appointment_id": "A05"}))
    run(db, tmp_path / "result.jsonl", {"M001"}, "test:tool-only", lambda: model)
    rows = proposal_rows(db)
    with database(db) as connection:
        connection.execute("UPDATE appointments SET slot_id='S-PR1-1110-0900' WHERE appointment_id='A05'")
    with SqliteSaver.from_conn_string(str(db)) as saver:
        resume(db, saver, Records(), inbox(db), {
            "reviewer": "staff", "approve": [row["proposal_id"] for row in rows], "reject": [],
        })
    with database(db) as connection:
        assert connection.execute("SELECT status FROM appointments WHERE appointment_id='A05'").fetchone()[0] == "booked"
        outcome = connection.execute(
            "SELECT result FROM audit_log WHERE proposal_id=?", (rows[1]["proposal_id"],)
        ).fetchone()[0]
        assert json.loads(outcome)["status"] == "failed"
