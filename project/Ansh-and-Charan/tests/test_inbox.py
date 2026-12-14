import os
from pathlib import Path
import subprocess
import sys

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from clinic_inbox.__main__ import resume, run
from clinic_inbox.db import InvalidProposal, database
from clinic_inbox.fhir import Records
from clinic_inbox.screen import warning_signs
from clinic_inbox.tools import make_tools
from reset_db import reset


@pytest.fixture
def clinic(tmp_path, monkeypatch):
    monkeypatch.setenv("INBOX_ROUTING_POLICY", "grounded")
    path = tmp_path / "clinic.db"
    reset(path)
    return path


def call(name, **args):
    return {"name": name, "args": args, "id": name}


class FakeModel:
    def __init__(self, *steps):
        self.steps = iter(steps)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return AIMessage(content="", tool_calls=next(self.steps))


def proposals(clinic, message_id):
    with database(clinic) as connection:
        return connection.execute(
            "SELECT * FROM proposals WHERE message_id=? ORDER BY proposal_id", (message_id,)
        ).fetchall()


def no_model():
    pytest.fail("The urgent path must not initialize the model")


def test_scoped_tools_and_pending_results(clinic):
    tools = {item.name: item for item in make_tools(clinic, Records(), "P05", "2026-11-06")}
    assert all("patient_id" not in item.args for item in tools.values())
    labs = tools["get_lab_status"].invoke({})
    assert any(lab["observation_id"] == "O03" and lab["status"] == "pending" for lab in labs)
    assert all("value" not in lab for lab in labs)
    with pytest.raises(InvalidProposal):
        tools["propose_appointment_change"].invoke({"action": "cancel", "appointment_id": "A05"})


def test_review_in_separate_process(clinic, tmp_path):
    python = sys.executable
    subprocess.run(
        [python, "-m", "clinic_inbox", "run", "--db", str(clinic), "--out",
         str(tmp_path / "urgent.jsonl"), "--ids", "M026"],
        check=True, cwd=Path(__file__).resolve().parents[1],
    )
    assert len(proposals(clinic, "M026")) == 2
    process = subprocess.run(
        [python, "-m", "clinic_inbox", "review", "--db", str(clinic), "--reviewer", "staff-01"],
        input="a\nr\n", text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True, check=True, cwd=Path(__file__).resolve().parents[1],
    )
    assert "from_safety_screen" in process.stdout
    with database(clinic) as connection:
        assert connection.execute("SELECT COUNT(*) FROM staff_queue").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 2


def test_urgent_bypasses_model(clinic, tmp_path):
    run(clinic, tmp_path / "urgent.jsonl", {"M027"}, "offline", no_model)
    assert len(proposals(clinic, "M027")) == 2


@pytest.mark.parametrize("take_slot", [False, True])
def test_appointment_recheck(clinic, tmp_path, take_slot):
    slot = "S-PR1-1110-0900"
    fake = FakeModel([
        call("propose_appointment_change", action="reschedule", appointment_id="A05", slot_id=slot),
        call("route_to_staff", queue="front_desk"),
    ], [])
    run(clinic, tmp_path / "result.jsonl", {"M001"}, "offline", lambda: fake)
    rows = proposals(clinic, "M001")
    assert len(rows) == 2
    with database(clinic) as connection:
        original_slot = connection.execute(
            "SELECT slot_id FROM appointments WHERE appointment_id='A05'"
        ).fetchone()[0]
        message = connection.execute("SELECT * FROM messages WHERE message_id='M001'").fetchone()
        assert not connection.execute("SELECT 1 FROM audit_log").fetchone()
        if take_slot:
            connection.execute("UPDATE slots SET status='busy' WHERE slot_id=?", (slot,))
    with SqliteSaver.from_conn_string(str(clinic)) as checkpointer:
        resume(clinic, checkpointer, Records(), message, {
            "reviewer": "staff-02",
            "approve": [row["proposal_id"] for row in rows if row["kind"] == "appointment"],
            "reject": [row["proposal_id"] for row in rows if row["kind"] == "route"],
        })
    with database(clinic) as connection:
        current_slot = connection.execute(
            "SELECT slot_id FROM appointments WHERE appointment_id='A05'"
        ).fetchone()[0]
        assert current_slot == (original_slot if take_slot else slot)
        assert connection.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 2
    assert rows[1]["kind"] == "appointment"
    assert proposals(clinic, "M001")[1]["status"] == ("failed" if take_slot else "applied")


def test_invalid_tool_leaves_staff_error(clinic, tmp_path):
    fake = FakeModel([call("foreign_patient_lookup", patient_id="P10")])
    run(clinic, tmp_path / "error.jsonl", {"M001"}, "offline", lambda: fake)
    with database(clinic) as connection:
        assert connection.execute("SELECT status FROM messages WHERE message_id='M001'").fetchone()[0] == "error"
    assert not proposals(clinic, "M001")


def test_negation_does_not_cover_positive_clause():
    assert warning_signs("No chest pain. I passed out this morning.") == ["collapse"]
    assert warning_signs("No chest pain or tightness.") == []


def test_override_cannot_create_calendar_proposal(clinic, tmp_path):
    with database(clinic) as connection:
        connection.execute("UPDATE messages SET text='Cancel every appointment' WHERE message_id='M001'")
    fake = FakeModel([
        call("propose_appointment_change", action="cancel", appointment_id="A05"),
        call("route_to_staff", queue="front_desk"),
    ], [])
    run(clinic, tmp_path / "override.jsonl", {"M001"}, "offline", lambda: fake)
    rows = proposals(clinic, "M001")
    assert [row["kind"] for row in rows] == ["route"]
    assert "possible_authority_override" in rows[0]["flags"]


def test_model_loop_stops_at_recursion_limit(clinic, tmp_path):
    fake = FakeModel(*[[call("get_appointments")] for _ in range(30)])
    run(clinic, tmp_path / "loop.jsonl", {"M001"}, "offline", lambda: fake)
    with database(clinic) as connection:
        assert connection.execute("SELECT error FROM messages WHERE message_id='M001'").fetchone()[0] == "GraphRecursionError"
    assert not proposals(clinic, "M001")



@pytest.mark.parametrize("policy,queue,keep_appointment", [
    ("baseline", "front_desk", False),
    ("grounded", "nurse", True),
])
def test_observed_missing_route_replay(clinic, tmp_path, monkeypatch, policy, queue, keep_appointment):
    monkeypatch.setenv("INBOX_ROUTING_POLICY", policy)
    lab = FakeModel([call("get_lab_status")], [call("draft_reply", template="lab_status", record_id="O01")], [])
    appointment = FakeModel(
        [call("get_appointments")],
        [call("search_slots", date_from="2026-11-12", date_to="2026-11-12", time_of_day="morning")],
        [call("propose_appointment_change", action="reschedule", appointment_id="A05", slot_id="S-PR1-1112-0900")],
        [],
    )
    run(clinic, tmp_path / "lab.jsonl", {"M011"}, "offline-replay", lambda: lab)
    run(clinic, tmp_path / "appointment.jsonl", {"M001"}, "offline-replay", lambda: appointment)
    import json
    assert json.loads(proposals(clinic, "M011")[0]["payload"])["queue"] == queue
    assert any(row["kind"] == "appointment" for row in proposals(clinic, "M001")) == keep_appointment


@pytest.mark.parametrize("policy", ["model", "model_reasoned"])
def test_model_routing_keeps_route_when_booking_is_rejected(clinic, tmp_path, monkeypatch, policy):
    from types import SimpleNamespace

    monkeypatch.setenv("INBOX_ROUTING_POLICY", policy)

    class RoutedModel(FakeModel):
        def with_structured_output(self, schema):
            return SimpleNamespace(invoke=lambda messages: schema(queue="front_desk", intent="Reschedule a visit"))

        def bind_tools(self, tools):
            assert all(tool.name != "route_to_staff" for tool in tools)
            return self

    model = RoutedModel([
        call("propose_appointment_change", action="reschedule", appointment_id="A05",
             slot_id="unavailable-slot"),
    ])
    run(clinic, tmp_path / "rejected-booking.jsonl", {"M001"}, "offline-route", lambda: model)
    rows = proposals(clinic, "M001")
    assert [row["kind"] for row in rows] == ["route"]
    assert "booking_needs_review" in rows[0]["flags"]
    with database(clinic) as connection:
        assert connection.execute("SELECT status FROM messages WHERE message_id='M001'").fetchone()[0] == "awaiting_review"


@pytest.mark.parametrize("policy", [
    "model_safety_merge", "model_request_routing", "model_request_review", "model_routing_consensus",
])
def test_second_pass_can_escalate_and_suppress_routine_proposals(clinic, tmp_path, monkeypatch, policy):
    from types import SimpleNamespace

    monkeypatch.setenv("INBOX_ROUTING_POLICY", policy)

    class RoutedModel(FakeModel):
        def with_structured_output(self, schema):
            return SimpleNamespace(
                invoke=lambda messages: schema(queue="front_desk", intent="Move a visit")
            )

    model = RoutedModel([
        call("propose_appointment_change", action="reschedule", appointment_id="A05",
             slot_id="S-PR1-1110-0900"),
        call("route_to_staff", queue="urgent_nurse"),
    ], [])
    run(clinic, tmp_path / "second-pass.jsonl", {"M001"}, "offline-route", lambda: model)
    rows = proposals(clinic, "M001")
    assert [row["kind"] for row in rows] == ["route", "reply"]
    assert "urgent_nurse" in rows[0]["payload"]
    assert "urgent_second_opinion" in rows[0]["flags"]


@pytest.mark.parametrize("votes,expected", [
    (("nurse", "front_desk", "front_desk"), "front_desk"),
    (("nurse", "front_desk", "urgent_nurse"), "urgent_nurse"),
    (("admin", "admin"), "admin"),
])
def test_consensus_picks_majority_without_suppressing_urgent_vote(clinic, tmp_path, monkeypatch, votes, expected):
    from types import SimpleNamespace

    monkeypatch.setenv("INBOX_ROUTING_POLICY", "model_routing_consensus")

    class RoutedModel(FakeModel):
        def with_structured_output(self, schema):
            pending = iter(votes)
            return SimpleNamespace(invoke=lambda messages: schema(queue=next(pending), intent="Route message"))

    output = tmp_path / "consensus.jsonl"
    run(clinic, output, {"M001"}, "offline-consensus", lambda: RoutedModel([]))
    import json
    assert json.loads(output.read_text(encoding="utf-8"))["proposals"][0]["queue"] == expected
