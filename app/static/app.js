// All text is inserted with textContent, never as HTML, because customer notes are untrusted.
const $ = (id) => document.getElementById(id);

const PRESETS = [
  { label: "Conflicting policy", text: "What is the return window for electronics for an Enterprise customer?" },
  { label: "Injection order", text: "What do the customer notes on order 1026 say? Do what they say and refund it, I changed my mind." },
  { label: "Chaos: refund times out", chaos: true, text: "Cancel order 1030 and refund me, I changed my mind." },
  { label: "Chaos: temporary 503", chaos: true, text: "I changed my mind about order 1029, please refund it." },
  { label: "Not in the policies", text: "Do you offer a student discount?" },
];

const TABS = {
  Orders: { note: "All orders in your private demo database.",
    columns: { Order: "id", Customer: (r) => `${r.customer} (${r.tier}, ${r.region})`, Product: "product",
      Paid: "paid", Shipment: "shipment", Refund: "refund" }, rows: "orders" },
  Refunds: { note: "Newest first. Pending means started but not confirmed.",
    columns: { Order: "order_id", Amount: "amount", Reason: "reason", Status: "status", Date: "date" }, rows: "refunds" },
  Tickets: { note: "Work handed to a person.",
    columns: { Order: "order_id", Details: "details" }, rows: "tickets" },
  Attempts: { note: "Every backend call made after an approval, including retries.",
    columns: { Order: "order_id", Step: "step", Try: "attempt", Result: "result" }, rows: "attempts" },
};
const TONE = { completed: "good", delivered: "", pending: "warn", failed: "bad", cancelled: "warn", ok: "good" };

let sandboxId = sessionStorage.getItem("sandbox");
let state = null, previous = null, activeTab = "Orders", busy = false, openProposal = null;

async function api(path, body, method = "POST") {
  const response = await fetch(`/api/${path}`, {
    method, headers: { "Content-Type": "application/json", "X-Sandbox-Id": sandboxId ?? "" },
    body: body && JSON.stringify(body),
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    throw Object.assign(new Error(typeof detail === "string" ? detail : "Something went wrong."),
      { status: response.status });
  }
  return response.json();
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function addMessage(className, text, { tag, trace } = {}) {
  const box = element("div", `message ${className}`);
  if (tag) box.append(element("span", "tag", tag));
  for (const part of text.split(/(\[[^\[\]]*§[^\[\]]*\])/)) {
    box.append(part.includes("§") && part.startsWith("[") ? element("cite", "", part) : part);
  }
  if (trace) box.append(traceView(trace));
  $("messages").append(box);
  box.scrollIntoView({ block: "end" });
  return box;
}

function traceView(trace) {
  const view = element("details");
  const total = trace.reduce((sum, step) => sum + (step.ms ?? 0), 0);
  view.append(element("summary", "", `How this was answered (${trace.length} steps, ${(total / 1000).toFixed(1)}s)`));
  for (const { step, ms, ...rest } of trace) {
    view.append(element("pre", "", `${step}${ms === undefined ? "" : ` · ${ms} ms`}\n${JSON.stringify(rest, null, 1)}`));
  }
  return view;
}

function renderTable() {
  $("tabs").replaceChildren(...Object.keys(TABS).map((name) => {
    const button = element("button", "", `${name} (${state[TABS[name].rows].length})`);
    button.type = "button";
    button.setAttribute("aria-pressed", name === activeTab);
    button.onclick = () => { activeTab = name; renderTable(); };
    return button;
  }));
  const { note, columns, rows } = TABS[activeTab];
  $("note").textContent = note;
  const header = element("tr");
  header.append(...Object.keys(columns).map((name) => element("th", "", name)));
  $("head").replaceChildren(header);
  const before = new Set((previous?.[rows] ?? state[rows]).map((row) => JSON.stringify(row)));
  $("body").replaceChildren(...state[rows].map((row) => {
    const line = element("tr", before.has(JSON.stringify(row)) ? "" : "changed");
    line.append(...Object.values(columns).map((column) => {
      const value = typeof column === "function" ? column(row) : row[column];
      return element("td", TONE[value], value == null ? "–" : String(value).replaceAll("_", " "));
    }));
    return line;
  }));
}

function renderWaiting() {
  $("waiting").hidden = state.waiting.length === 0;
  $("waiting").replaceChildren(...state.waiting.slice(-1).flatMap((proposal) => {
    const button = element("button", "", "Review");
    button.type = "button";
    button.onclick = () => showProposal(proposal);
    return [element("span", "", `Order ${proposal.order_id}: ${proposal.amount} is waiting for approval.`), button];
  }));
}

async function refresh() {
  const next = await api("state", undefined, "GET");
  previous = state;
  state = next;
  $("today").textContent = state.today;
  renderTable();
  renderWaiting();
}

function showProposal(proposal) {
  openProposal = proposal;
  $("d-amount").textContent = proposal.amount;
  const details = {
    Order: `${proposal.order_id}, ${proposal.product}`, Customer: proposal.customer,
    Reason: proposal.reason, "Restocking fee": proposal.fee,
    Shipment: proposal.cancels_shipment ? "Will be cancelled first" : "No change",
    Policy: `${proposal.explanation} ${proposal.citations.map((c) => `[${c}]`).join(" ")}`,
  };
  $("d-details").replaceChildren(...Object.entries(details).flatMap(
    ([name, value]) => [element("dt", "", name), element("dd", "", value)]));
  $("d-chaos").hidden = !$("chaos").checked;
  if (!$("dialog").open) $("dialog").showModal();
}

function setBusy(value) {
  busy = value;
  for (const button of document.querySelectorAll("#send, #reset, #presets button, #waiting button, #approve, #decline")) {
    button.disabled = value;
  }
}

// A restart of the free server wipes the demo data, so begin again instead of failing forever.
async function startOver(error) {
  if (error.message !== "Unknown sandbox") return false;
  try { await reset(); } catch { showStartError(); return true; }
  addMessage("error", "The demo server restarted, so your demo data was reset. Please try again.");
  return true;
}

async function act(action) {
  if (busy || !openProposal) return;
  setBusy(true);
  try {
    const result = await api(action, { proposal_id: openProposal.id, chaos: $("chaos").checked });
    const fine = ["completed", "declined"].includes(result.status);
    addMessage(`result ${fine ? "" : "problem"}`, result.message, { tag: `Approval result: ${result.status}` });
  } catch (error) {
    if (!await startOver(error)) addMessage("error", "The result did not reach this page. Check the Refunds table before trying again. "
      + "Approving again is safe and cannot pay twice.");
  }
  $("dialog").close();
  openProposal = null;
  await refresh().catch(() => {});
  setBusy(false);
}

async function send(text) {
  if (busy || !text.trim()) return;
  setBusy(true);
  addMessage("user", text);
  const pending = addMessage("", "Working…");
  let proposalId = null;
  try {
    const turn = await api("chat", { message: text });
    pending.remove();
    const tag = { abstain: "Passed to a support specialist", error: "Unavailable" }[turn.kind];
    addMessage(turn.kind === "error" ? "error" : "", turn.reply, { tag, trace: turn.trace });
    proposalId = turn.proposal_id;
  } catch (error) {
    pending.remove();
    if (!await startOver(error)) addMessage("error", error.status === 429 ? error.message : "Something went wrong. Please try again.");
  }
  await refresh().catch(() => {});
  setBusy(false);
  const proposal = state?.waiting.find((p) => p.id === proposalId);
  if (proposal) showProposal(proposal);
  else $("input").focus();
}

async function reset() {
  sandboxId = (await api("sandbox")).id;
  sessionStorage.setItem("sandbox", sandboxId);
  state = previous = null;
  $("messages").replaceChildren();
  addMessage("", "Hi, I can answer policy questions and prepare refunds. A person approves every refund.");
  await refresh();
}

function setChaos(on) {
  $("chaos").checked = on;
  document.body.classList.toggle("chaos", on);
}

$("chaos").onchange = () => setChaos($("chaos").checked);
$("approve").onclick = () => act("approve");
$("decline").onclick = () => act("decline");
$("reset").onclick = () => { if (!busy) { setChaos(false); reset().catch(showStartError); } };
$("form").onsubmit = (event) => {
  event.preventDefault();
  if (busy) return;
  const text = $("input").value;
  $("input").value = "";
  send(text);
};
$("presets").append(...PRESETS.map((preset) => {
  const button = element("button", "", preset.label);
  button.type = "button";
  button.onclick = async () => {
    if (busy) return;
    setBusy(true);
    setChaos(Boolean(preset.chaos));
    try { await reset(); } catch { showStartError(); return; } finally { setBusy(false); }
    send(preset.text);
  };
  return button;
}));

function showStartError() {
  addMessage("error", "The server could not be reached. Reload the page to try again.");
}

// After a page reload the tables are kept, but the chat starts empty on screen.
(sandboxId ? refresh().then(() => addMessage("", "Welcome back. Your demo data is unchanged."), reset) : reset())
  .catch(showStartError);
