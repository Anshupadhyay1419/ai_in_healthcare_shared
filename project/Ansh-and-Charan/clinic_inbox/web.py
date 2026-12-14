"""Local browser interface for the synthetic clinic inbox."""
import argparse
from hmac import compare_digest
from ipaddress import IPv4Address, IPv4Network
import json
import os
from secrets import token_urlsafe
import sqlite3
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from dotenv import load_dotenv
from langgraph.checkpoint.sqlite import SqliteSaver

from reset_db import reset

from .__main__ import model_factory, process_message, resume
from .db import database, ensure_message_columns, now, workflow_lock
from .fhir import Records
from .graph import config

ASSETS = Path(__file__).with_name("web_assets")
STATIC = {
    "/": ("index.html", "text/html"),
    "/staff": ("index.html", "text/html"),
    "/patient": ("patient.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/patient.js": ("patient.js", "text/javascript"),
}
DEFAULT_MODEL = "ollama:qwen3:4b-instruct-2507-q4_K_M"


def checkpoint_trace(path, message_id):
    events = []
    with SqliteSaver.from_conn_string(str(path)) as saver:
        snapshots = list(saver.list(config(message_id)))
    for snapshot in reversed(snapshots):
        state = snapshot.checkpoint["channel_values"]
        for name in state:
            if not name.startswith("branch:to:"):
                continue
            step = name.removeprefix("branch:to:")
            updates = {channel: value for _, channel, value in snapshot.pending_writes or []}
            messages = updates.get("messages", [])
            events.append({
                "step": step,
                "complete": bool(updates),
                "warnings": updates.get("warnings", []),
                "queue": updates.get("initial_queue"),
                "tools": [item.name for item in messages if getattr(item, "type", "") == "tool"],
            })
    return events


class Workspace:
    def __init__(self, path, model_id):
        self.path = path
        self.model_id = model_id
        self.records = Records()
        self.lock = Lock()
        ensure_message_columns(path)

    def messages(self):
        with database(self.path) as connection:
            rows = connection.execute(
                """SELECT message_id, patient_id, text, sent, status, sender_name FROM messages
                   WHERE deleted_at IS NULL
                   ORDER BY CASE WHEN message_id LIKE 'WEB-%' THEN rowid END DESC NULLS LAST, message_id"""
            )
            return [dict(row, name=row["sender_name"] or self.records.names.get(row["patient_id"], row["patient_id"]))
                    for row in rows]

    def create_message(self, body):
        patient, message = body.get("patient_id"), body.get("text")
        sender_name = body.get("sender_name")
        if sender_name is not None:
            if (patient is not None or not isinstance(sender_name, str) or not sender_name.strip()
                    or len(sender_name) > 80 or not sender_name.isprintable()):
                raise ValueError("Enter a demo patient name of up to 80 characters.")
            sender_name = sender_name.strip()
            patient, identity = f"GUEST-{uuid4().hex}", "demo_guest"
        else:
            if not isinstance(patient, str) or patient not in self.records.names:
                raise ValueError("Choose a synthetic patient.")
            identity = "portal_login"
        if not isinstance(message, str) or not message.strip() or len(message) > 1500:
            raise ValueError("Enter a message of up to 1,500 characters.")
        message_id = f"WEB-{uuid4().hex[:12]}"
        with database(self.path) as connection:
            # Keep new messages on the demo calendar's timeline.
            sent = connection.execute("SELECT MAX(sent) FROM messages").fetchone()[0]
            if not sent:
                sent = connection.execute("SELECT MIN(start) FROM slots").fetchone()[0]
            if not sent:
                raise ValueError("Load the demo fixtures before composing a message.")
            connection.execute(
                """INSERT INTO messages (message_id, patient_id, channel, identity, sent, text, sender_name)
                   VALUES (?, ?, 'portal', ?, ?, ?, ?)""",
                (message_id, patient, identity, sent, message.strip(), sender_name),
            )
        return {"message_id": message_id}

    def details(self, message_id):
        with database(self.path) as connection:
            message = connection.execute(
                "SELECT * FROM messages WHERE message_id=? AND deleted_at IS NULL", (message_id,)
            ).fetchone()
            if message is None:
                raise LookupError("Message not found.")
            proposals = []
            for row in connection.execute(
                "SELECT * FROM proposals WHERE message_id=? ORDER BY proposal_id", (message_id,)
            ):
                proposal = dict(row)
                proposal["payload"] = json.loads(proposal["payload"])
                proposal["flags"] = json.loads(proposal["flags"])
                slot_id = proposal["payload"].get("slot_id")
                if slot_id:
                    slot = connection.execute("SELECT start FROM slots WHERE slot_id=?", (slot_id,)).fetchone()
                    proposal["slot_start"] = slot["start"] if slot else None
                proposals.append(proposal)
            audit = [
                dict(row, result=json.loads(row["result"]))
                for row in connection.execute(
                    """SELECT a.*, p.kind FROM audit_log a JOIN proposals p USING(proposal_id)
                       WHERE p.message_id=? ORDER BY a.audit_id""", (message_id,)
                )
            ]
            appointments = [dict(row) for row in connection.execute(
                "SELECT appointment_id,service,start,status FROM appointments WHERE patient_id=? ORDER BY start",
                (message["patient_id"],),
            )]
            queued = connection.execute(
                "SELECT queue,priority FROM staff_queue WHERE message_id=? ORDER BY item_id DESC LIMIT 1",
                (message_id,),
            ).fetchone()
            outbox = connection.execute(
                """SELECT COUNT(*) FROM outbox JOIN proposals USING(proposal_id)
                   WHERE proposals.message_id=?""", (message_id,)
            ).fetchone()[0]
            has_checkpoints = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='checkpoints'"
            ).fetchone()
        return {
            "message": dict(message, name=message["sender_name"] or
                            self.records.names.get(message["patient_id"], message["patient_id"])),
            "proposals": proposals, "audit": audit, "appointments": appointments,
            "queued": dict(queued) if queued else None, "outbox": outbox,
            "trace": checkpoint_trace(self.path, message_id) if has_checkpoints else [],
        }

    def act(self, message_id, action, body):
        if not self.lock.acquire(blocking=False):
            raise ValueError("Another operation is running. Wait for it to finish.")
        try:
            if action == "delete":
                with workflow_lock(self.path), database(self.path) as connection:
                    result = connection.execute(
                        "UPDATE messages SET deleted_at=? WHERE message_id=? AND deleted_at IS NULL",
                        (now(), message_id),
                    )
                    if result.rowcount != 1:
                        raise LookupError("Message not found.")
                return {"message_id": message_id}
            with database(self.path) as connection:
                message = connection.execute(
                    "SELECT * FROM messages WHERE message_id=? AND deleted_at IS NULL", (message_id,)
                ).fetchone()
            if message is None:
                raise LookupError("Message not found.")
            with SqliteSaver.from_conn_string(str(self.path)) as checkpoints:
                if action == "run":
                    if message["status"] != "new":
                        raise ValueError("Only new messages can be processed.")
                    process_message(
                        self.path, message, self.model_id, model_factory(self.model_id), self.records, checkpoints,
                    )
                else:
                    reviewer, approve, reject = (body.get(key) for key in ("reviewer", "approve", "reject"))
                    if (message["status"] != "awaiting_review" or not isinstance(reviewer, str)
                            or not reviewer.strip() or len(reviewer) > 80
                            or not all(isinstance(group, list) and all(type(item) is int for item in group)
                                       for group in (approve, reject))):
                        raise ValueError("Select a decision for every pending proposal and enter a reviewer name.")
                    pending = {item["proposal_id"] for item in self.details(message_id)["proposals"]
                               if item["status"] == "pending"}
                    if not pending or set(approve + reject) != pending or len(approve + reject) != len(pending):
                        raise ValueError("Every pending proposal needs exactly one decision.")
                    resume(self.path, checkpoints, self.records, message,
                           {"reviewer": reviewer.strip(), "approve": approve, "reject": reject})
            return self.details(message_id)
        finally:
            self.lock.release()


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        self.log_message("%s %s %s %s", self.command, urlsplit(self.path).path, code, size)

    def authorize(self, url):
        token = self.server.share_token
        if token is None:
            return True
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        session = cookie.get("clinic_share")
        if session and compare_digest(session.value.encode(), token.encode()):
            return True
        key = parse_qs(url.query).get("share", [""])[0]
        if self.command == "GET" and url.path == "/" and compare_digest(key.encode(), token.encode()):
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", f"clinic_share={token}; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        else:
            self.respond({"error": "Open the full Wi-Fi share link to access this demo."}, 403)
        return False

    def respond(self, value, status=200, content_type="application/json"):
        data = json.dumps(value, ensure_ascii=False).encode("utf-8") if content_type == "application/json" else value
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self, method):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        allowed_hosts = {f"{self.server.server_address[0]}:{port}"}
        if self.server.server_address[0] == "127.0.0.1":
            allowed_hosts.add(f"localhost:{port}")
        if host not in allowed_hosts:
            self.respond({"error": "Use the printed local address."}, 403)
            return
        url = urlsplit(self.path)
        if not self.authorize(url):
            return
        path = url.path
        parts = path.strip("/").split("/")
        workspace = self.server.workspace
        try:
            if method == "GET" and path in STATIC:
                filename, content_type = STATIC[path]
                self.respond((ASSETS / filename).read_bytes(), content_type=content_type)
            elif method == "GET" and path == "/api/messages":
                patients = [{"id": key, "name": value} for key, value in workspace.records.names.items()]
                self.respond({"messages": workspace.messages(), "model": workspace.model_id, "patients": patients})
            elif method == "GET" and path == "/api/patients":
                self.respond({"patients": [{"id": key, "name": value}
                                           for key, value in workspace.records.names.items()]})
            elif method == "GET" and len(parts) == 3 and parts[:2] == ["api", "messages"]:
                self.respond(workspace.details(parts[2]))
            elif method == "POST" and (path == "/api/messages" or (
                len(parts) == 4 and parts[:2] == ["api", "messages"] and parts[3] in {"run", "review", "delete"}
            )):
                if self.headers.get("Origin") not in {None, f"http://{host}"} or self.headers.get_content_type() != "application/json":
                    self.respond({"error": "Use the local dashboard to submit changes."}, 403)
                    return
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 8192:
                    raise ValueError("Invalid request size.")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("Expected a JSON object.")
                if path == "/api/messages":
                    self.respond(workspace.create_message(body), 201)
                else:
                    self.respond(workspace.act(parts[2], parts[3], body))
            else:
                self.respond({"error": "Page not found."}, 404)
        except LookupError as error:
            self.respond({"error": str(error)}, 404)
        except ValueError as error:
            self.respond({"error": str(error)}, 400)
        except sqlite3.Error:
            self.respond({"error": "The database is unavailable. Try refreshing the page."}, 503)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("demo.db"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", type=IPv4Address, default=IPv4Address("127.0.0.1"),
                        help="Loopback or this computer's private Wi-Fi IPv4 address")
    args = parser.parse_args()
    private_ranges = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if str(args.host) != "127.0.0.1" and not any(args.host in IPv4Network(net) for net in private_ranges):
        parser.error("--host must be loopback or a private Wi-Fi IPv4 address")
    load_dotenv()
    if not args.db.exists():
        reset(args.db)
    with ThreadingHTTPServer((str(args.host), args.port), Handler) as server:
        server.workspace = Workspace(args.db, os.environ.get("AGENT_MODEL") or DEFAULT_MODEL)
        server.share_token = None if str(args.host) == "127.0.0.1" else token_urlsafe(24)
        address = f"http://{args.host}:{server.server_port}"
        if server.share_token:
            address += f"/?share={server.share_token}"
        print(f"Dashboard: {address}  |  Database: {args.db}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
