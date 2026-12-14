"""The browser review uses the same durable workflow as the CLI."""
import json

from clinic_inbox.__main__ import run
from clinic_inbox.db import database
from clinic_inbox.web import Workspace
from reset_db import reset


def test_browser_reviews_an_inbox_item_processed_by_terminal(tmp_path):
    path = tmp_path / "inbox.db"
    output = tmp_path / "run.jsonl"
    reset(path)

    def unused_model():
        raise AssertionError("Urgent screen should bypass the model")

    run(path, output, {"M026"}, "offline", unused_model)
    assert json.loads(output.read_text(encoding="utf-8"))["error"] is None

    workspace = Workspace(path, "offline")
    pending = workspace.details("M026")
    assert pending["message"]["status"] == "awaiting_review"
    assert pending["queued"] is None
    assert [step["step"] for step in pending["trace"]] == ["screen", "urgent", "record", "review"]
    route, reply = pending["proposals"]

    result = workspace.act("M026", "review", {
        "reviewer": "browser-test",
        "approve": [route["proposal_id"]],
        "reject": [reply["proposal_id"]],
    })
    assert result["message"]["status"] == "done"
    assert result["trace"][-1]["step"] == "execute"
    assert result["queued"]["queue"] == "urgent_nurse"
    assert result["outbox"] == 0
    assert len(result["audit"]) == 2
    workspace.act("M026", "delete", {})
    assert all(row["message_id"] != "M026" for row in workspace.messages())
    with database(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM staff_queue").fetchone()[0] == 1


def test_web_composer_persists_new_message_for_the_existing_workflow(tmp_path):
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    from clinic_inbox.web import Handler

    path = tmp_path / "composer.db"
    reset(path)
    workspace = Workspace(path, "offline")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.workspace = workspace
        server.share_token = None
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            site = f"http://127.0.0.1:{server.server_port}"
            base = f"{site}/api/messages"
            with urlopen(site + "/patient", timeout=5) as page:
                markup = page.read().decode("utf-8")
                assert 'id="patient-form"' in markup and 'id="message-list"' not in markup
            with urlopen(site + "/staff", timeout=5) as page:
                markup = page.read().decode("utf-8")
                assert 'id="message-list"' in markup and 'id="patient-form"' not in markup
            with urlopen(site + "/api/patients", timeout=5) as result:
                assert set(json.load(result)) == {"patients"}

            def post(body):
                return urlopen(Request(base, json.dumps(body).encode(),
                                       headers={"Content-Type": "application/json"}), timeout=5)

            import pytest
            with pytest.raises(HTTPError) as error:
                post({"patient_id": "unknown", "text": "Hello"})
            assert error.value.code == 400
            with post({"patient_id": "P07", "text": "I have chest pain."}) as result:
                assert result.status == 201
                message_id = json.load(result)["message_id"]
            with urlopen(base, timeout=5) as result:
                data = json.load(result)
            assert data["messages"][0]["message_id"] == message_id
            assert data["messages"][0]["status"] == "new"
            assert data["messages"][0]["patient_id"] == "P07"
            assert len(data["messages"]) == 41
            assert workspace.act(message_id, "run", {})["message"]["status"] == "awaiting_review"

            with post({"sender_name": "Demo newcomer", "text": "I have chest pain."}) as result:
                guest_id = json.load(result)["message_id"]
            with urlopen(base, timeout=5) as result:
                guest = json.load(result)["messages"][0]
            assert guest["message_id"] == guest_id
            assert guest["name"] == "Demo newcomer"
            assert guest["patient_id"].startswith("GUEST-")
            result = Workspace(path, "offline").act(guest_id, "run", {})
            assert result["message"]["status"] == "awaiting_review"
            assert result["appointments"] == []
            delete = Request(f"{base}/{guest_id}/delete", b"{}",
                             headers={"Content-Type": "application/json"})
            with urlopen(delete, timeout=5) as response:
                assert json.load(response)["message_id"] == guest_id
            with pytest.raises(HTTPError) as error:
                urlopen(f"{base}/{guest_id}", timeout=5)
            assert error.value.code == 404
        finally:
            server.shutdown()
            thread.join()
