
"use strict";

const $ = (id) => document.getElementById(id);
const state = { messages: [], filter: "all", selected: null, busy: false, request: 0 };
const statuses = { new: "New", awaiting_review: "Needs review", done: "Reviewed", error: "Error",
  pending: "Pending", applied: "Applied", rejected: "Rejected", failed: "Failed", approved: "Approved" };
const queues = { front_desk: "Front desk", nurse: "Nurse", clinician: "Clinician",
  admin: "Admin", urgent_nurse: "Urgent nurse" };
const kinds = { route: "Staff queue", appointment: "Appointment change", reply: "Draft reply" };
const stepNames = { screen: "Urgent screen", classify: "Model routing", agent: "Model pass",
  urgent: "Urgent proposal path", tools: "Patient and calendar tools", record: "Save proposals",
  review: "Staff review", execute: "Apply decisions" };
const flags = { booking_needs_review: "Booking needs manual review", urgent_second_opinion: "Second pass escalated",
  routing_needs_review: "Check the suggested queue", from_safety_screen: "Fixed urgent screen",
  possible_authority_override: "Possible authority override", cancellation: "Appointment cancellation" };

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[character]
  ));
}

function chip(value) {
  return `<span class="chip ${esc(value)}">${esc(statuses[value] || value)}</span>`;
}

function dateTime(value) {
  const match = String(value || "").match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})/);
  if (!match) return value || "";
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${Number(match[3])} ${months[Number(match[2]) - 1]} ${match[1]} · ${match[4]}`;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const payload = await response.json();
  if (!response.ok) throw Error(payload.error || "The request could not be completed.");
  return payload;
}

function notice(text, error = false) {
  $("notice").textContent = text;
  $("notice").hidden = !text;
  $("notice").classList.toggle("error", error);
}

function renderList() {
  const query = $("search").value.trim().toLowerCase();
  const visible = state.messages.filter((message) => (
    (state.filter === "all" || message.status === state.filter) &&
    `${message.message_id} ${message.name} ${message.text}`.toLowerCase().includes(query)
  ));
  $("visible-count").textContent = `${visible.length} shown`;
  $("message-list").innerHTML = visible.map((message) =>
    `<button class="item ${message.message_id === state.selected ? "selected" : ""}"
       type="button" data-message="${esc(message.message_id)}"
       aria-pressed="${message.message_id === state.selected}" ${state.busy ? "disabled" : ""}>
       <div class="item-top"><strong>${esc(message.name)}</strong>${chip(message.status)}</div>
       <small>${esc(message.message_id)} · ${esc(dateTime(message.sent))}</small>
       <p>${esc(message.text)}</p>
     </button>`
  ).join("") || `<p class="empty">No messages match this view.</p>`;
  for (const button of $("message-list").querySelectorAll("button")) {
    button.addEventListener("click", () => select(button.dataset.message, true));
  }
  document.querySelectorAll("[data-filter]").forEach((button) => {
    const active = state.filter === button.dataset.filter;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", active);
  });
}

async function refreshList(watch = false) {
  const result = await api("/api/messages");
  if (watch && state.busy) return;
  const previous = new Map(state.messages.map((message) => [message.message_id, message.status]));
  const arrived = result.messages.filter((message) =>
    message.message_id.startsWith("WEB-") && !previous.has(message.message_id));
  if (state.loaded && arrived.length) {
    $("incoming-text").textContent = arrived.length === 1
      ? "New message from " + arrived[0].name
      : arrived.length + " new patient messages";
    $("open-incoming").dataset.message = arrived[0].message_id;
    $("incoming").hidden = false;
  }
  if (watch && previous.size === result.messages.length &&
      result.messages.every((message) => previous.get(message.message_id) === message.status)) return;
  state.messages = result.messages;
  state.loaded = true;
  $("model").textContent = result.model;
  for (const [status, id] of Object.entries({
    new: "new-count", awaiting_review: "review-count", done: "done-count", error: "error-count",
  })) {
    $(id).textContent = state.messages.filter((message) => message.status === status).length;
  }
  renderList();
}

function stepDescription(event) {
  if (!event.complete) return state.busy ? "In progress" : "Step did not finish";
  if (event.step === "screen") return event.warnings.length
    ? `Warning signs detected · ${event.warnings.map((item) => item.replaceAll("_", " ")).join(", ")}`
    : "No fixed urgent pattern matched.";
  if (event.step === "classify") return `Suggested queue · ${queues[event.queue] || "Pending"}`;
  if (event.step === "tools") return event.tools.map((item) => item.replaceAll("_", " ")).join(", ") || "Tool calls finished.";
  return {
    urgent: "Prepared urgent nurse routing without a model call.",
    agent: "The model evaluated the message and available tool results.",
    record: "Proposals saved for review.",
    review: "Workflow paused for a staff decision.",
    execute: "Reviewed decisions recorded in the audit log.",
  }[event.step] || "Step recorded.";
}

function renderTrace(trace) {
  $("timeline").innerHTML = trace.length ? trace.map((event) =>
    `<li><span class="step ${event.complete ? "complete" : "current"}"></span><div>
      <strong>${esc(stepNames[event.step] || event.step)}</strong><p>${esc(stepDescription(event))}</p>
    </div></li>`
  ).join("") : `<li><p>The trace will appear as the agent runs.</p></li>`;
}

function proposalDescription(proposal) {
  const payload = proposal.payload;
  if (proposal.kind === "route") return queues[payload.queue] || payload.queue;
  if (proposal.kind === "reply") return payload.text;
  const appointment = payload.appointment_id ? ` ${payload.appointment_id}` : "";
  const slot = proposal.slot_start ? ` · ${dateTime(proposal.slot_start)}` : "";
  return `${payload.action.charAt(0).toUpperCase()}${payload.action.slice(1)}${appointment}${slot}`;
}

function renderDetails(data) {
  const { message, proposals, trace, audit, appointments, queued, outbox } = data;
  if (message.message_id !== state.selected) return;
  const canReview = message.status === "awaiting_review";
  const proposalRows = proposals.map((proposal) => {
    const urgent = proposal.payload.priority === "urgent";
    const label = kinds[proposal.kind] || proposal.kind;
    return `<div class="proposal">
      <div><h3>${esc(label)} ${urgent ? '<span class="chip urgent">Urgent</span>' : ""}</h3>
      <p>${esc(proposalDescription(proposal))}</p></div>
      ${canReview && proposal.status === "pending" ? `<label class="choice">
        <span class="sr">Decision for ${esc(label)}</span>
        <select required data-proposal="${proposal.proposal_id}">
          <option value="">Choose decision</option><option value="approve">Approve</option><option value="reject">Reject</option>
        </select></label>` : chip(proposal.status)}
      ${proposal.flags.length ? `<p class="flags">${esc(proposal.flags.map((item) => flags[item] || item.replaceAll("_", " ")).join(" · "))}</p>` : ""}
    </div>`;
  }).join("");
  const outcome = audit.map((entry) =>
    `<div class="outcome"><strong>${esc(kinds[entry.kind])} · ${esc(entry.decision)}</strong>
    <div class="subtle">${esc(entry.reviewer)} · ${esc(dateTime(entry.at))} UTC</div>
    ${entry.result.reason ? `<p>${esc(entry.result.reason)}</p>` : ""}</div>`
  ).join("");
  const calendar = appointments.map((entry) =>
    `<div class="outcome"><strong>${esc(entry.service)}</strong>
     <div class="subtle">${esc(entry.appointment_id)} · ${esc(dateTime(entry.start))} · ${esc(entry.status)}</div></div>`
  ).join("");
  $("details").innerHTML = `<section class="card inner">
    <div class="detail-head"><div><h2>${esc(message.name)}</h2>
    <p class="subtle">${esc(message.message_id)} · ${esc(dateTime(message.sent))}</p></div>${chip(message.status)}</div>
    <p class="message-text">${esc(message.text)}</p>
    <div class="action-row"><button class="button quiet delete-message" id="delete-message" type="button">Delete message</button></div>
    ${message.status === "new" ? `<div class="action-row">
      <button class="button" id="run" type="button">Run agent</button><span class="subtle">Prepares proposals for staff review.</span></div>` : ""}
    ${message.error ? `<p class="action-row">Processing stopped · ${esc(message.error)}</p>` : ""}
    </section>
    <section class="card inner"><div class="detail-head"><h2>Processing trace</h2><span class="subtle">From saved workflow steps</span></div>
    <ol id="timeline" class="timeline"></ol></section>
    <section class="card inner"><h2>${canReview ? "Review proposals" : "Proposals"}</h2>
    <form id="review-form">${proposalRows || '<p class="subtle">No proposals yet.</p>'}
    ${canReview ? `<div class="review-footer"><label for="reviewer">Reviewer name
      <input id="reviewer" required maxlength="80" autocomplete="off" placeholder="e.g. staff-01"></label>
      <button class="button" id="submit-review">Apply decisions</button></div>` : ""}
    </form></section>
    ${audit.length ? `<section class="card inner"><h2>Audit log</h2>${outcome}</section>` : ""}
    ${message.status === "done" ? `<section class="card inner"><h2>Applied outcomes</h2>
      <p>${queued ? `Staff queue · ${esc(queues[queued.queue])}` : "No staff queue entry was added."}</p>
      <p class="subtle">${outbox ? `${outbox} draft saved to the simulated outbox.` : "No draft was added to the outbox."}</p></section>` : ""}
    <details class="card inner"><summary>Patient calendar</summary>${calendar || '<p class="subtle">No appointments for this patient.</p>'}</details>`;
  renderTrace(trace);
  $("run")?.addEventListener("click", () => act("run", {}));
  $("delete-message").addEventListener("click", deleteSelected);
  $("review-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const reviewer = $("reviewer").value.trim();
    if (!reviewer) { notice("Enter a reviewer name.", true); return; }
    const body = { reviewer, approve: [], reject: [] };
    $("review-form").querySelectorAll("select").forEach((input) => (
      body[input.value].push(Number(input.dataset.proposal))
    ));
    act("review", body);
  });
}

function messagePath(messageId = state.selected) {
  return `/api/messages/${encodeURIComponent(messageId)}`;
}

async function select(messageId, scroll = false) {
  if (state.busy) return;
  state.selected = messageId;
  renderList();
  const request = ++state.request;
  try {
    const data = await api(messagePath(messageId));
    if (request !== state.request) return;
    renderDetails(data);
    if (scroll && window.matchMedia("(max-width: 760px)").matches) $("details").scrollIntoView({ block: "start" });
  } catch (error) {
    if (request === state.request) notice(error.message, true);
  }
}

async function act(action, body) {
  if (state.busy) return;
  state.busy = true;
  state.request += 1;
  renderList();
  const messageId = state.selected;
  const path = messagePath(messageId);
  $("details").querySelectorAll("button, select, input").forEach((input) => { input.disabled = true; });
  notice(action === "run" ? `Processing ${messageId}…` : `Applying decisions for ${messageId}…`);
  let reading = false;
  const timer = action === "run" ? setInterval(async () => {
    if (reading || !state.busy) return;
    reading = true;
    try {
      const data = await api(path);
      if (state.busy && state.selected === messageId && $("timeline")) renderTrace(data.trace);
    } catch {
      // The run request reports the final result.
    } finally { reading = false; }
  }, 1200) : null;
  try {
    const data = await api(`${path}/${action}`, body);
    notice(data.message.error ? `Processing stopped · ${data.message.error}` :
      action === "run" ? "Proposals are ready for staff review." : "Decisions applied. See the audit log.", Boolean(data.message.error));
  } catch (error) {
    notice(error.message, true);
  } finally {
    clearInterval(timer);
    state.busy = false;
    try {
      await refreshList();
      await select(messageId);
    } catch (error) { notice(error.message, true); }
  }
}

async function deleteSelected() {
  if (state.busy || !window.confirm("Remove this message from the staff inbox?")) return;
  const messageId = state.selected;
  state.busy = true;
  state.request += 1;
  $("delete-message").disabled = true;
  try {
    await api(messagePath(messageId) + "/delete", {});
  } catch (error) {
    notice(error.message, true);
    $("delete-message").disabled = false;
    return;
  } finally { state.busy = false; }
  state.selected = null;
  if ($("open-incoming").dataset.message === messageId) $("incoming").hidden = true;
  $("details").innerHTML = '<div class="card empty">Select a message to view it.</div>';
  try {
    await refreshList();
    const first = $("message-list").querySelector("[data-message]");
    if (first) await select(first.dataset.message);
    notice("Message removed from the staff inbox.");
  } catch (error) { notice("Message removed. Refresh to update the inbox.", true); }
}

document.querySelectorAll("[data-filter]").forEach((button) => button.addEventListener("click", () => {
  if (state.busy) return;
  state.filter = button.dataset.filter;
  renderList();
  const first = $("message-list").querySelector("[data-message]");
  if (first) select(first.dataset.message);
  else {
    state.selected = null;
    state.request += 1;
    $("details").innerHTML = '<div class="card empty">There are no messages in this view.</div>';
  }
}));
$("search").addEventListener("input", renderList);
$("open-incoming").addEventListener("click", () => {
  if (state.busy) return;
  state.filter = "all";
  $("search").value = "";
  select($("open-incoming").dataset.message, true);
  $("incoming").hidden = true;
});
$("refresh").addEventListener("click", async () => {
  if (state.busy) return;
  try {
    await refreshList();
    if (state.selected) await select(state.selected);
  } catch (error) { notice(error.message, true); }
});

refreshList().then(() => {
  if (state.messages.length) select(state.messages[0].message_id);
  else $("details").innerHTML = '<div class="card empty">There are no messages in this database.</div>';
}).catch((error) => {
  $("details").innerHTML = '<div class="card empty">The inbox could not be loaded.</div>';
  notice(error.message, true);
});

let polling = false;
setInterval(async () => {
  if (polling || !state.loaded || state.busy || document.hidden) return;
  polling = true;
  try {
    await refreshList(true);
  } catch {
    // A brief connection loss should not interrupt a staff review.
  } finally {
    polling = false;
  }
}, 2000);

