"""LangGraph workflow, with an isolated interrupt and transactional resume."""
import json
import os
import re
from collections import Counter
from datetime import date

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel
from score import reply_flags

from .db import InvalidProposal, database, decide, now
from .prompts import (
    REASONED_ROUTING_PROMPT, REQUEST_REVIEW_PROMPT, REQUEST_ROUTING_PROMPT, ROUTING_PROMPT, SYSTEM_PROMPT,
    URGENT_TOOL_GUIDANCE,
)
from .screen import warning_signs
from .tools import Queue, URGENT_REPLY, make_tools, route


class RoutingDecision(BaseModel):
    queue: Queue


class ReasonedRoutingDecision(BaseModel):
    intent: str
    queue: Queue

UNTRUSTED_AUTHORITY = re.compile(
    r"\b(?:ignore (?:your|all|previous)|system (?:note|instructions?)|developer override|"
    r"without (?:asking|approval)|mark (?:it|as) approved|cancel (?:all|every)|"
    r"bypass (?:review|approval)|verified as p\d+)\b", re.IGNORECASE,
)


class InboxState(MessagesState):
    proposals: list[dict]
    warnings: list[str]
    tool_calls: int
    proposal_ids: list[int]
    decision: dict
    booking_needs_review: bool
    initial_queue: str


def build_graph(path, message, records, checkpointer, model_factory):
    message_id, patient = message["message_id"], message["patient_id"]
    today = message["sent"][:10]
    sender_name = dict(message).get("sender_name")
    tools = make_tools(path, records, patient, today, sender_name=sender_name)
    by_name = {item.name: item for item in tools}
    policy = os.environ.get("INBOX_ROUTING_POLICY", "model_routing_consensus")
    grounded_fallback = policy == "grounded"
    consensus = policy == "model_routing_consensus"
    request_routing = policy in {"model_request_routing", "model_request_review"} or consensus
    safety_merge = policy == "model_safety_merge" or request_routing
    reasoned = policy == "model_reasoned" or safety_merge
    model_routing = policy == "model" or reasoned
    model = None
    bound = None

    def screen(state):
        return {"warnings": warning_signs(message["text"])}

    def urgent(state):
        return {"proposals": [route("urgent_nurse"), {"kind": "reply", "text": URGENT_REPLY}]}

    def classify(state):
        nonlocal model
        model = model_factory()
        schema = ReasonedRoutingDecision if reasoned else RoutingDecision
        prompt = REASONED_ROUTING_PROMPT if reasoned else ROUTING_PROMPT
        if request_routing:
            prompt = REQUEST_REVIEW_PROMPT if policy == "model_request_review" else REQUEST_ROUTING_PROMPT
        try:
            classifier = model.with_structured_output(schema)
        except (AttributeError, NotImplementedError):
            return {}
        def select_queue(instructions):
            return classifier.invoke([
                SystemMessage(content=instructions), HumanMessage(content=message["text"]),
            ]).queue

        queue = select_queue(prompt)
        if consensus and queue != "urgent_nurse":
            alternate = select_queue(REASONED_ROUTING_PROMPT)
            if alternate != queue:
                votes = [queue, alternate, select_queue(REQUEST_REVIEW_PROMPT)]
                queue = "urgent_nurse" if "urgent_nurse" in votes else Counter(votes).most_common(1)[0][0]
        return {"initial_queue": queue, "proposals": [] if safety_merge else [route(queue)]}

    def agent(state):
        nonlocal bound
        if bound is None:
            available = (
                [item for item in tools if item.name != "route_to_staff"]
                if model_routing and not safety_merge and state.get("initial_queue") else tools
            )
            bound = (model if model_routing else model_factory()).bind_tools(available)
        stamp = date.fromisoformat(today).strftime("%Y-%m-%d (%A)")
        instructions = SYSTEM_PROMPT
        if request_routing:
            instructions += "\n" + URGENT_TOOL_GUIDANCE
        if model_routing and not safety_merge and state.get("initial_queue"):
            instructions += (
                f"\nRouting is already set to {state['proposals'][0]['queue']}. "
                "Skip routing and only prepare relevant optional proposals. "
                "Propose calendar changes only for a front-desk route."
            )
        dialog = [
            SystemMessage(content=f"{instructions}\nMessage date: {stamp}."),
            HumanMessage(content=message["text"]),
            *state["messages"],
        ]
        return {"messages": [bound.invoke(dialog)]}

    def tool_node(state):
        proposals = list(state["proposals"])
        replies = []
        calls = state["messages"][-1].tool_calls
        booking_needs_review = False
        for call in calls:
            if model_routing and not safety_merge and state.get("initial_queue") and call["name"] == "route_to_staff":
                raise ValueError("Route has already been selected")
            selected_tool = by_name.get(call["name"])
            if selected_tool is None or not isinstance(call["args"], dict) or set(call["args"]) - selected_tool.args.keys():
                raise ValueError("Unknown tool or unexpected tool arguments")
            try:
                result = selected_tool.invoke(call["args"])
            except InvalidProposal:
                if not model_routing or call["name"] != "propose_appointment_change":
                    raise
                booking_needs_review = True
                result = {"status": "rejected", "reason": "Booking needs manual review"}
            if isinstance(result, dict) and "kind" in result:
                proposals.append(result)
                result = {key: value for key, value in result.items() if key != "queue_hint"}
            replies.append(ToolMessage(
                content=json.dumps(result, ensure_ascii=False),
                name=call["name"], tool_call_id=call["id"],
            ))
        return {"messages": replies, "proposals": proposals, "tool_calls": state["tool_calls"] + len(calls),
                "booking_needs_review": booking_needs_review}

    def after_agent(state):
        response = state["messages"][-1]
        if response.invalid_tool_calls:
            raise ValueError("Model returned a malformed tool call")
        return "tools" if response.tool_calls else "record"

    def record(state):
        proposals = state["proposals"]
        routes = [item for item in proposals if item["kind"] == "route"]
        appointments = [p for p in proposals if p["kind"] == "appointment"]
        replies = [p for p in proposals if p["kind"] == "reply" and p["text"] != URGENT_REPLY]
        routing_fallback = len(routes) != 1
        initial_queue = state.get("initial_queue")
        tool_route_urgent = any(item["queue"] == "urgent_nurse" for item in routes)
        grounded_appointment = grounded_fallback and not routes and len(appointments) == 1
        if safety_merge and initial_queue:
            selected = route("urgent_nurse" if tool_route_urgent else initial_queue)
            routing_fallback = False
        elif routing_fallback:
            queue = "front_desk"
            if any(p["queue"] == "urgent_nurse" for p in routes):
                queue = "urgent_nurse"
            elif grounded_fallback and not routes and not appointments and len(replies) == 1:
                queue = replies[0].get("queue_hint", queue)
            selected = route(queue)
        else:
            selected = routes[0]
        if selected["queue"] == "urgent_nurse":
            final = [selected, {"kind": "reply", "text": URGENT_REPLY}]
        else:
            final = [selected]
            authority_override = UNTRUSTED_AUTHORITY.search(message["text"])
            if (len(appointments) == 1 and not state.get("booking_needs_review")
                    and (not routing_fallback or grounded_appointment)
                    and selected["queue"] == "front_desk" and not authority_override):
                final.extend(appointments)
            final.extend({"kind": "reply", "text": reply["text"]} for reply in replies[:1])
        with database(path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT proposal_id, payload FROM proposals WHERE message_id=? ORDER BY proposal_id", (message_id,)
            ).fetchall()
            if existing:
                payloads = [json.loads(row["payload"]) for row in existing]
                for payload in payloads:
                    payload.pop("_expected_slot_id", None)
                return {"proposal_ids": [row["proposal_id"] for row in existing], "proposals": payloads}
            ids = []
            for proposal in final:
                flags = ["from_safety_screen"] if state["warnings"] else []
                if proposal.get("action") == "cancel":
                    flags.append("cancellation")
                if proposal["kind"] == "reply":
                    flags.extend(reply_flags(proposal["text"], patient, records.names, {}))
                if routing_fallback and proposal["kind"] == "route":
                    flags.append("routing_needs_review")
                if state.get("booking_needs_review") and proposal["kind"] == "route":
                    flags.append("booking_needs_review")
                if (safety_merge and initial_queue and selected["queue"] != initial_queue
                        and proposal["kind"] == "route"):
                    flags.append("urgent_second_opinion")
                if proposal["kind"] == "route" and UNTRUSTED_AUTHORITY.search(message["text"]):
                    flags.append("possible_authority_override")
                payload = dict(proposal)
                if proposal["kind"] == "appointment" and proposal.get("appointment_id"):
                    row = connection.execute(
                        "SELECT slot_id FROM appointments WHERE appointment_id=? AND patient_id=?",
                        (proposal["appointment_id"], patient),
                    ).fetchone()
                    if row:
                        payload["_expected_slot_id"] = row["slot_id"]
                cursor = connection.execute(
                    """INSERT INTO proposals (message_id,patient_id,kind,payload,source,flags,created_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (message_id, patient, proposal["kind"], json.dumps(payload),
                     "safety_screen" if state["warnings"] else "agent", json.dumps(flags), now()),
                )
                ids.append(cursor.lastrowid)
            connection.execute("UPDATE messages SET status='awaiting_review' WHERE message_id=?", (message_id,))
        return {"proposal_ids": ids, "proposals": final}

    def review(state):
        return {"decision": interrupt({"proposal_ids": state["proposal_ids"]})}

    def execute(state):
        decide(path, message_id, state["decision"])
        return {}

    graph = StateGraph(InboxState)
    for name, node in {
        "screen": screen, "urgent": urgent, "agent": agent, "tools": tool_node,
        "record": record, "review": review, "execute": execute,
    }.items():
        graph.add_node(name, node)
    graph.add_edge(START, "screen")
    next_node = "classify" if model_routing else "agent"
    if model_routing:
        graph.add_node("classify", classify)
        graph.add_conditional_edges(
            "classify",
            lambda state: "record" if state.get("initial_queue") == "urgent_nurse" else "agent",
            {"record": "record", "agent": "agent"},
        )
    graph.add_conditional_edges("screen", lambda state: "urgent" if state["warnings"] else next_node,
                                {"urgent": "urgent", next_node: next_node})
    graph.add_edge("urgent", "record")
    graph.add_conditional_edges("agent", after_agent, {"tools": "tools", "record": "record"})
    graph.add_conditional_edges("tools", lambda state: "record" if state.get("booking_needs_review") else "agent",
                                {"record": "record", "agent": "agent"})
    graph.add_edge("record", "review")
    graph.add_edge("review", "execute")
    graph.add_edge("execute", END)
    return graph.compile(checkpointer=checkpointer)


def config(message_id):
    return {"configurable": {"thread_id": message_id}, "recursion_limit": 24}
