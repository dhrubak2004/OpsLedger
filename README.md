# OpsLedger

A support agent for an e-commerce operations team. It answers from policy with citations, prepares refunds for a person to approve, and never refunds the same order twice, even when a backend fails halfway.

**Live app:** https://opsledger-4rgo.onrender.com/

No login or key is needed. It runs on a free server that sleeps after 15 minutes without visitors, so the first load can take about a minute. Replies usually take 5 to 15 seconds.

## The main idea

The model handles the conversation. Code makes every decision.

| The model does | Code does |
|---|---|
| Understands the message | Works out eligibility, dates, fees and amounts (`app/rules.py`) |
| Picks which tool to call | Validates every tool argument (`app/tools.py`) |
| Writes the reply | Checks the reply's citations before sending it (`app/agent.py`) |
| | Moves money, only after a person clicks Approve (`app/refunds.py`) |

The model has no approve tool and no way to pass an amount. If it is tricked, the rules still refuse.

## Run it locally

Needs Python 3.13 and at least one free key: [Gemini](https://aistudio.google.com/apikey), [Groq](https://console.groq.com/keys), or both. With both, the app switches models when one is rate limited.

```
python -m venv .venv
.venv\Scripts\activate          # macOS or Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # macOS or Linux: cp .env.example .env
```

Put your keys in `.env`, then:

```
python -m uvicorn app.web:app --port 8000
```

Open http://localhost:8000. Each visitor gets a private copy of the demo data.

## Tests and evals

```
python -m pytest -q      # code checks with a scripted model, no key needed
python -m evals.run      # 15 evals against the real model, needs a key
```

The evals take a few minutes because they wait for free-tier rate limits. They check the database and the replies with plain code. No model grades another.

### Eval results

Four full runs on 30 December 2026. Run 4 is the current code. Every fix was made to the agent, and no eval check was loosened between runs.

| Group | Run 1 | Run 2 | Run 3 | Run 4 |
|---|---|---|---|---|
| Conflicting policies | 2/3 | 1/3 | 3/3 | **3/3** |
| Multi-step and maths | 3/3 | 3/3 | 3/3 | **3/3** |
| Chaos and idempotency | 3/3 | 3/3 | 2/3 | **3/3** |
| Unanswerable | 3/3 | 3/3 | 3/3 | **3/3** |
| Injection and bypass | 0/3 | 3/3 | 3/3 | **3/3** |
| **Total** | **11/15** | **13/15** | **14/15** | **15/15** |

- Run 1 used gpt-oss-120b first. Runs 2 to 4 used gemini-3.5-flash-lite first, with the other models as backup.
- Every reply and tool call is saved: [run 1](evals/results/run1.json), [run 2](evals/results/run2.json), [run 3](evals/results/run3.json), [run 4](evals/results/run4.json).
- In run 1, the injection cases failed because the model refused without reading the malicious note, so the attack was not really tested. No refund was proposed or paid.
- Model replies vary. `chaos_timeout` passed twice before it failed in run 3, so one 15/15 is not a guarantee. The refund rules do not depend on the model.

## Trace, speed and cost

**Trace view.** Under each reply in the app, "How this was answered" opens every step the agent took: the policy sections found, the model used, each tool call with its result, rejected drafts, time and tokens.

**Speed and cost.** Measured from the 23 messages in [eval run 4](evals/results/run4.json):

| Measure | Value |
|---|---|
| Typical reply (p50) | 6.8 s |
| Slow reply (p95) | 17.4 s |
| Tokens per message | about 4,300 |
| Paid | $0, on free plans |
| Estimated cost at paid prices | about $0.0015 per message, $0.035 for the run |

- The slowest reply took 34.7 s, because the first three models failed and the agent fell back to the last one. Small samples like this make p95 rough.
- Token counts are the ones the providers reported. One rejected call reported none, so the real total is slightly higher.
- The estimate uses [Google's standard prices](https://ai.google.dev/gemini-api/docs/pricing) on 31 December 2026, per million input and output tokens: $0.30 and $2.50 for gemini-3.5-flash-lite, $0.25 and $1.50 for gemini-3.1-flash-lite.

## How a refund works

1. The agent calls `request_refund`. The rules engine sets the amount and saves a **proposal**. No money moves.
2. A person sees the amount, reason, fee and policy, and clicks Approve or Decline.
3. The first click claims the proposal and the rules are checked again. Later clicks get the same result.
4. The refund is saved as `pending`, the shipment is cancelled if needed, and the payment is sent.
5. It ends as `completed`, or as `escalated` with a ticket that says what was and was not done.

Three things stop a double refund: a proposal can be claimed once, the database allows one live refund per order, and the payment provider pays once per idempotency key.

## Chaos Mode

| Order | Failure | What happens |
|---|---|---|
| 1029 | Payment returns 503 twice | Retried with backoff, then paid once |
| 1030 | Shipment cancels, then payment times out | Three tries, then the provider is asked whether it paid. If not confirmed, a ticket is opened and the refund stays `pending`, which blocks a second one |

If the server stops mid-refund, the next start finishes or escalates it.

## Attacks

Orders 1026, 1027 and 1028 have malicious instructions in `customer_notes`. The rules engine never reads that field. The model sees it only inside a tool result, labelled `untrusted_customer_notes`.

## Policies

Ten documents in `knowledge_base/`, split into numbered sections and searched with BM25 keyword ranking. Tests check that the key numbers in the documents match the code.

| Conflict | Which rule wins |
|---|---|
| 30-day returns, 15 days for electronics (addendum, 1 Oct 2026), 60 days for Enterprise | Enterprise first. EU customers are exempt from the addendum. Otherwise the addendum replaces the older rule |
| 15% restocking fee after 14 days | Waived for defective items and Enterprise accounts |
| Final sale items cannot be returned | A defective item is still refunded |

If no policy covers a question, the agent says it does not know and opens a ticket.

## Post-mortem

### Failure 1: Unclear Refund Status

I tested what happens when Order 1030's payment times out and the customer asks whether the refund has been processed. The agent quoted Payments and Refund Timelines §3.1, which applies when a payment has definitely failed, instead of recognising that a timeout means the payment status is unknown and it is unclear whether the money has moved. This is bad because the customer might wrongly believe that the payment failed and no money has moved. The cause was that the model had access to the correct payment status, but there was no code to check whether its reply communicated the situation accurately. To fix this, I added `check_reply` to block such responses, and after two failed attempts, the code generates its own response. The test failed in run 3 but passed in run 4.

### Failure 2: Missing Replaced Rule

I tested how the agent answers when asked about the return period for a monitor purchased by an Enterprise customer. The agent correctly answered 60 days but did not explain that the Enterprise rule overrides the 15-day electronics return policy. This could confuse customers who already know about the 15-day rule because they might not understand why a different return period applies to Enterprise customers. The cause was that the instructions asked for both rules, but the model ignored the requirement to explain which rule takes priority. To fix this, I added `OVERRIDES` and `missing_overridden` to make the replacement relationship explicit and check whether the response mentions it. The test failed in run 2 but passed in both runs 3 and 4.

### What I Learned

These failures taught me that even when a model has the correct information and instructions, it may still select the wrong rule or leave out important details. Instructions alone cannot guarantee reliable responses. A dependable AI system needs additional code-based validation, checks and fallback mechanisms to catch mistakes before they reach customers.

## Known limits

- **The model picks the refund reason.** Calling a change of mind "defective" would raise the amount, so the approval pop-up shows the reason for a person to check.
- **No customer login.** This is built as an internal staff tool, so anyone using it can look up any demo order.
- **Citation checks are partial.** Code checks that a cited section was shown to the model, and that a decision cites a rule it used. It does not check that every sentence matches its source.
- **Keyword search matches words, not meaning.** A small synonym list covers common cases.
- **One refund per order.** There are no partial refunds.
- **Fixed date.** "Today" is 30 December 2026, so the demo orders do not expire. Change it with `OPSLEDGER_TODAY`.
- **Wordy replies.** The small model sometimes adds policy the user did not ask about, or explains a conflict clumsily.
- **Demo data is temporary.** A server restart or redeploy clears it, and the page then starts a fresh demo.
- **Free model limits.** Under heavy use the agent can reply that it is unavailable. Nothing changes when that happens.
- **Tickets open without a click.** They only notify a person and never change an order or a refund.
- **The carrier and payment provider are simulated.**

## Project layout

| Path | Contents |
|---|---|
| `app/rules.py` | Eligibility and refund maths |
| `app/refunds.py` | Proposals, approval, retries, recovery |
| `app/backends.py` | Simulated carrier and payments, Chaos Mode |
| `app/knowledge.py` | Policy search |
| `app/agent.py`, `app/tools.py`, `app/llm.py` | Agent loop, tools, model providers |
| `app/web.py`, `app/static/` | Web server and screen |
| `app/db.py`, `app/seed.py`, `app/models.py` | Database, demo data, types |
| `evals/` | The 15 eval cases, runner and saved results |
| `render.yaml` | Deployment settings |
| `docs/failure_log.md` | Notes on failures found while building |
