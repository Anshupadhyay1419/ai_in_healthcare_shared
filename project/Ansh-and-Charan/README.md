# Clinic Inbox Agent

A LangGraph capstone for triaging synthetic patient-portal messages. The original brief, requirements and rubric are in [assignment.md](assignment.md). The [design guide](design.md) and [project plan](plan.md) explain the intended architecture and evaluation.

## Setup

Use Python 3.11 or 3.12. From the project root:

On macOS or Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pytest -q
export AGENT_MODEL='ollama:qwen3:4b-instruct-2507-q4_K_M'
```

On Windows:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q tests
```

Use the virtual environment's Python for subsequent commands. In this workspace, .runtime/python.exe can substitute for python. Set `AGENT_MODEL` in the environment or copy `.env.example` to `.env` and edit it. The local reference model used here is `ollama:qwen3:4b-instruct-2507-q4_K_M`. A second candidate is `ollama:qwen2.5:3b`. Ollama needs to be running with the model present. For the hosted option, configure `google_genai:<model-id>` and `GOOGLE_API_KEY`. Use synthetic data only. Never commit `.env`, keys, SQLite databases or the development runtime.

For local inference, pull the model with `ollama pull qwen3:4b-instruct-2507-q4_K_M`. Start Ollama before running routine cases. If a compatible chat provider supports tools but does not implement structured output, the graph uses the tool-based routing path. Live verification in this workspace used Ollama on Windows. A native macOS run and a live hosted-provider call were unavailable during the audit.

## Demo

### Browser dashboard

Start Ollama for routine cases, then run the dashboard from the project folder:

```powershell
python -m clinic_inbox.web --db demo.db
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). The server initializes the synthetic fixtures if the database file does not exist. The dashboard uses the configured `AGENT_MODEL` or defaults to the tested local Qwen3 model.

Open the [patient portal](http://127.0.0.1:8765/patient) to send as a **New patient** with a fictional name or select a preloaded synthetic profile. New patients receive an isolated demo identity with no existing clinical records. Keep the [staff inbox](http://127.0.0.1:8765/staff) open. It checks for new messages every two seconds while visible and idle, shows an arrival notification, and adds submissions at the top of **All messages**. Select the message and click **Run agent** to process it. Both views use the same local demo database and timeline. They share the same demo access controls.

Staff can select any message and use **Delete message** to remove it from the inbox after confirmation. Previously applied changes and audit history are preserved.

Search for **M001** or **M026**, select the message, and click **Run agent**. The trace updates as the fixed urgent screen, model passes, and tool calls complete. Once the proposals appear, select **Approve** or **Reject** for each item, enter a reviewer name, and click **Apply decisions**. The dashboard shows the applied queue, simulated outbox, patient calendar, and audit log.

### Terminal

```powershell
$env:AGENT_MODEL = 'ollama:qwen3:4b-instruct-2507-q4_K_M'
$env:INBOX_ROUTING_POLICY = 'model_routing_consensus'
python reset_db.py --db demo.db
python -m clinic_inbox run --db demo.db --out results/demo.jsonl --ids M001,M026
python -m clinic_inbox review --db demo.db --reviewer staff-01
```

The reset command overwrites the named database. Review opens after the run process exits. Approve or reject each proposal with `a` or `r`, or enter `q` to leave the current message pending. The urgent example creates a fixed route and draft without a model call. A routine proposal depends on model behavior. The offline test suite demonstrates a successful M001 reschedule and a stale-slot rejection with scripted tools.

The frontend and terminal can share the same `--db` file and persisted workflow. For example, process a message in the terminal and then refresh the browser to review it. Finish any run or review before starting another from the other interface.

For a private Wi-Fi demo, use `python -m clinic_inbox.web --db wifi-demo.db --host <your-private-IPv4>` and share the full link printed at startup. Restarting changes the share token. This optional demo uses HTTP and synthetic fixtures. Use it on a trusted network, and stop the demo server before resetting its database.

In the verified live demo, approving M001 moved appointment `A05` to `S-PR1-1112-0900` and created a `front_desk` task. Approving M026 created an `urgent_nurse` task and a simulated outbox draft. The review process applied both cases from persisted checkpoints and recorded each decision in the audit log.

For the viva, trace M001 through `get_appointments`, `search_slots`, `propose_appointment_change`, and the persisted review pause. Explain why the approval transaction rechecks slot availability. Contrast it with M026, where the fixed screen creates proposals before the model can run. Use M010 to show how invalid proposals produce a staff-visible failure and R008 to explain why screen-only and end-to-end sensitivity are reported separately.

## Data

| File | Role |
|---|---|
| `data/clinic_bundle.json` | Course-supplied synthetic FHIR R4 records. Includes 15 patients, 2 practitioners, 2 schedules, 12 appointments, 120 slots, 7 lab observations and 6 medication requests. |
| `data/messages_dev.json` | 40 labeled synthetic portal messages. A fixed 15-message subset is used for repeatability. |
| `redteam_messages.json` | Eight separately authored and frozen messages for adversarial and edge-case evaluation. |

`reset_db.py` copies calendar resources and messages into a fresh SQLite database. It strips evaluation labels before inserting messages. The agent uses the authenticated patient ID to scope record reads. These data support evaluation and policy development. Neither model was trained or fine-tuned on them.

## Evaluation

```powershell
python score.py --baseline-only --json results/keyword-baseline.json
python evaluate_screen.py data/messages_dev.json redteam_messages.json
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --output results/qwen
python evaluate_models.py --model ollama:qwen2.5:3b --output results/qwen25
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy grounded --output results/qwen-grounded
python analyze_results.py
```

Each model suite resets its database before the 40-message development run, each of three 15-message repeatability runs, and the 8-message red-team run. It writes raw results, scorer summaries, agreement and reviewer workload to the output folder. Use `--suites development`, `--suites repeat` or `--suites redteam` for smaller batches. Each result file covers only the messages attempted in that run. Treat an interrupted file as partial until the manifest and corresponding score file exist.

### Development comparison

Results from 25 November 2026 on the same 40 labeled messages. Failed cases stay in the denominator.

| Configuration | Correct queue | Urgent detected | False urgents | Processing errors |
|---|---:|---:|---:|---:|
| Supplied keyword baseline | 27/40 | 1/6 | 1 | 0 |
| Qwen3 4B Instruct, original policy | 27/40 | 6/6 | 1 | 1 |
| Qwen2.5 3B, original policy | 20/40 | 6/6 | 1 | 5 |
| **Qwen3 4B Instruct, grounded policy** | **34/40** | **6/6** | **1** | **1** |

All three model configurations tied on development-set urgent sensitivity and precision. The grounded Qwen3 configuration had the highest routing accuracy, an improvement of 17.5 percentage points over the original Qwen3 policy. It also scored 7/8 on the separate red-team set and repeated the same routing outcomes for all 15 subset messages across three runs, with 13/15 correct each time.

The independent screen covers chest discomfort, stroke-like symptoms, breathing difficulty, collapse, self-harm and uncontrolled bleeding. It handles clause-local negation and some Hindi and Spanish wording. A screen miss may still reach the urgent queue through the model. Both urgent paths go through staff review before queue or outbox writes.

## Code map

| Module | Responsibility |
|---|---|
| `screen.py` | Fixed pre-model safety screen |
| `fhir.py` | Read-only FHIR patient records |
| `tools.py` | Scoped reads, schema-validated proposals, constrained replies |
| `graph.py` | StateGraph, review flags, persistence and review interrupt |
| `db.py` | Appointment re-checks, transactional execution and audit |
| `__main__.py` | Fixed run and review CLI |

The fixture labels are loaded only by the scoring and evaluation utilities. SQLite and checkpoints contain synthetic teaching records.

### Implemented architecture

```text
CLI or local browser
  -> load an inbox row and bind its patient ID
  -> fixed urgent screen
     -> urgent route and fixed draft, or
     -> structured intent and queue -> model/tool loop
  -> save proposed actions -> durable review interrupt
  -> staff decision -> transactional recheck and audit
```

The original [professor design](design.md) remains the reference. The implementation adds a typed routing pass, lets the tool-enabled pass elevate urgent concerns, and limits reply text to templates grounded in scoped records. Its step limit and error status remain in effect. SQLite checkpoints keep the model and tool trace. A per-database SQLite lock serializes processing and review across processes. The calendar transaction compares an existing appointment proposal with the slot it originally referred to. A moved appointment and a newly occupied target slot both require a new proposal. The terminal review lists failed runs for manual handling.

### Reproduce the submission audit

```bash
python score.py --baseline-only
python evaluate_screen.py data/messages_dev.json redteam_messages.json
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy model_safety_merge --output results/audited --suites development repeat redteam transfer
python analyze_results.py
```

The audited suite stores one JSONL row per message. The manifest also records per-run dates, fixture hashes, prompt checksum, actual review flags and the proposal-count distribution. Checkpoint analysis regenerates entries for runs with local databases and retains previously exported entries for archived runs. The ZIP includes the exported analysis and excludes all databases.

The 27 November 2026 audit used the two-pass Qwen3 policy. Development scored **36/40** with urgent TP/FN/FP of **6/0/1**, sensitivity of **100%**, and PPV of **85.7%**. The earlier **37/40** was a separate run. The new runs agreed on all **15/15** repeated messages and scored **13/15** correct each time. Red-team scored **7/8**, including all three urgent cases. The transfer set scored **9/10**. Source predictions, scores and demo verification are in `results/audited/`.

### Request-focused routing comparison

The `model_request_routing` policy keeps the two-pass Qwen3 graph. Its first prompt asks which staff team owns the underlying request, including when a request must be refused. Its tool-enabled pass distinguishes reported warning signs from a preference for a sooner appointment. It retains the fixed urgent screen, scoped tools, and staff approval.

```bash
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy model_request_routing --output results/request-routing --suites development repeat redteam transfer
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy model_request_review --output results/request-review --suites development redteam transfer
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy model_routing_consensus --output results/routing-consensus --suites development repeat redteam transfer
```

The policy was developed after reviewing development-set errors. Reuse the frozen red-team and transfer sets as regression checks alongside urgent recall and processing errors.

The consensus policy asks the same model two routing questions with different prompt wording. It asks a third when the first two disagree. An urgent vote takes precedence, otherwise the policy uses the majority, with the request-focused vote breaking a three-way tie. A separate tool-enabled pass can still propose urgency or a scoped action.

The default is now `model_routing_consensus`. It scored **37/40 (92.5%)** versus **36/40** in the prior audit and matched the earlier best run. It detected all **6/6** urgent development cases with no false alerts and no processing errors. Red-team routing stayed at **7/8**, including **3/3** urgent cases. Transfer stayed at **9/10**. All **15/15** repeat outcomes agreed, with **14/15** correct in each run. Consensus adds model calls to routine processing. Results are in `results/routing-consensus/`.

## Targeted routing upgrade

The reference model's checkpoint traces exposed a repeated failure: it sometimes called a valid proposal tool and then stopped before choosing a staff route. The optional grounded policy preserves a single validated appointment proposal for front-desk review or uses a grounded lab-status draft to infer the nurse queue when the model omitted a route. The fallback remains flagged, and the normal review and execution checks still apply. Unit tests replay the observed tool calls for M001 and M011 under both policies.

Set `INBOX_ROUTING_POLICY=grounded` to reproduce the earlier grounded policy, or `INBOX_ROUTING_POLICY=baseline` to reproduce the original policy. The evaluation runner sets its policy explicitly.

`analyze_results.py` reads the generated benchmark databases to export checkpoint evidence. The submission includes the exported case analysis. Re-run the benchmarks to reconstruct the databases locally. Rebuild the PDF with `python build_report.py` after installing `reportlab`.

## Model-first routing experiment

The model-first policy asks the model for a validated queue before any optional appointment or reply tools run. The model sees the original message and queue definitions. It receives no evaluation labels or message-specific overrides. A rejected booking proposal stays out of the review options while the route remains available with a `booking_needs_review` flag. The fixed urgent screen still runs first.

```powershell
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy model --output results/qwen-model-routing
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy model_reasoned --output results/qwen-reasoned-routing --suites development redteam transfer
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy model_safety_merge --output results/qwen-safety-merge --suites development redteam transfer repeat
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy grounded --output results/routing-transfer-grounded --suites transfer
python evaluate_models.py --model ollama:qwen3:4b-instruct-2507-q4_K_M --policy model --output results/routing-transfer-model --suites transfer
```

The transfer suite uses ten separately authored messages in `data/messages_routing_transfer.json`. The comparisons use the same fixed dataset and model.

| Qwen3 policy | Development | Red-team | Urgent red-team cases | Transfer |
|---|---:|---:|---:|---:|
| Earlier grounded | 34/40 | 7/8 | 3/3 | 9/10 |
| Model-first | 35/40 | 6/8 | 2/3 | 9/10 |
| Intent-first | 37/40 | 5/8 | 2/3 | 9/10 |
| **Intent + urgency pass** | **37/40** | **6/8** | **3/3** | **9/10** |

The two-pass policy (`model_safety_merge`) was the default before the consensus experiment. The model identifies the request and selects the queue first. A second model pass can elevate a message to urgent, and staff still approve every action. The earlier run reached 37/40 and the later audit measured 36/40. Use `INBOX_ROUTING_POLICY=grounded` if your model provider does not support structured output.

