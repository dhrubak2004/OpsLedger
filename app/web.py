"""The web server: python -m uvicorn app.web:app

Every visitor gets a private sandbox, which is their own copy of the demo database plus their
chat. One visitor's refunds never change what another sees.
"""
import logging
import os
import re
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path
from threading import Lock
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import Session, run_turn
from app.backends import Backends, get_backends
from app.clock import business_today
from app.db import connect, lookup_order
from app.llm import LLM
from app.models import Proposal, ProposalStatus
from app.refunds import approve, decline, dollars, get_proposal, recover_interrupted
from app.rules import evaluate
from app.seed import seed

DATA_DIR = Path(os.environ.get("OPSLEDGER_DATA_DIR")
                or Path(tempfile.gettempdir()) / "opsledger_sandboxes")
STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_SANDBOXES = 300
MAX_AGE_SECONDS = 24 * 3600
MAX_MESSAGES = 40  # per sandbox, so one visitor cannot use up the free LLM quota


class Sandbox:
    def __init__(self, path: Path):
        self.path = path
        self.session = Session()
        self.chat_lock = Lock()  # one message at a time, so the history stays in order
        self.messages = 0


sandboxes: dict[str, Sandbox] = {}
llm = LLM()


@asynccontextmanager
async def lifespan(_: FastAPI):
    """On startup, finish or escalate any refund that a crash cut off."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for path in DATA_DIR.glob("*.db"):
        try:
            with closing(connect(path)) as conn:
                recover_interrupted(conn, business_today(), Backends())
        except sqlite3.Error:
            logging.exception("Could not check %s", path.name)
    yield


app = FastAPI(title="OpsLedger", lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = "default-src 'self'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-cache"
    return response


def _remove_old_sandboxes() -> None:
    files = sorted(DATA_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime)
    too_many = max(0, len(files) - MAX_SANDBOXES + 1)
    for number, path in enumerate(files):
        if number < too_many or time.time() - path.stat().st_mtime > MAX_AGE_SECONDS:
            sandboxes.pop(path.stem, None)
            try:
                path.unlink(missing_ok=True)
            except OSError:  # still open in another request, so leave it for next time
                pass


def get_sandbox(x_sandbox_id: Annotated[str, Header()] = "") -> Sandbox:
    # The id becomes a file name, so accept only the exact format we generate.
    if not re.fullmatch(r"[0-9a-f]{32}", x_sandbox_id):
        raise HTTPException(404, "Unknown sandbox")
    sandbox = sandboxes.get(x_sandbox_id)
    if sandbox is None:
        path = DATA_DIR / f"{x_sandbox_id}.db"
        if not path.exists():
            raise HTTPException(404, "Unknown sandbox")
        # The server restarted: the database survived, the chat did not.
        sandbox = sandboxes.setdefault(x_sandbox_id, Sandbox(path))
    return sandbox


CurrentSandbox = Annotated[Sandbox, Depends(get_sandbox)]


class ChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=1000)


class ProposalBody(BaseModel):
    proposal_id: str
    chaos: bool = False


def describe_proposal(conn: sqlite3.Connection, proposal: Proposal) -> dict:
    """What the approval pop-up shows. The person must see the reason, since the model chose it."""
    order = lookup_order(conn, proposal.order_id, business_today())
    decision = evaluate(order, proposal.reason, business_today())
    return {"id": proposal.id, "order_id": order.order_id, "customer": order.customer_name,
            "product": order.product, "reason": proposal.reason.value.replace("_", " "),
            "amount": dollars(proposal.amount_cents),
            "fee": dollars(decision.restocking_fee_cents),
            "cancels_shipment": proposal.cancel_shipment_first,
            "explanation": decision.explanation, "citations": decision.citations}


@app.post("/api/sandbox")
def create_sandbox() -> dict:
    _remove_old_sandboxes()
    sandbox_id = uuid4().hex
    path = DATA_DIR / f"{sandbox_id}.db"
    with closing(connect(path)) as conn:
        seed(conn)
    sandboxes[sandbox_id] = Sandbox(path)
    return {"id": sandbox_id}


@app.get("/api/state")
def state(sandbox: CurrentSandbox) -> dict:
    """Everything the tables show, read fresh from the database."""
    with closing(connect(sandbox.path)) as conn:
        orders = conn.execute("""
            SELECT o.id, a.name AS customer, a.tier, a.region, o.product,
                   o.item_cents + o.shipping_cents AS paid, s.status AS shipment,
                   (SELECT r.status FROM refunds r WHERE r.order_id = o.id
                    ORDER BY r.id DESC LIMIT 1) AS refund
            FROM orders o JOIN accounts a ON a.id = o.account_id
            JOIN shipments s ON s.order_id = o.id ORDER BY o.id""").fetchall()
        refunds = conn.execute("SELECT order_id, amount_cents, reason, status, created_on"
                               " FROM refunds ORDER BY id DESC").fetchall()
        tickets = conn.execute("SELECT order_id, details FROM escalations"
                               " ORDER BY id DESC").fetchall()
        attempts = conn.execute(
            "SELECT p.order_id, l.step, l.attempt, l.result FROM execution_log l"
            " JOIN proposals p ON p.id = l.proposal_id ORDER BY l.id DESC").fetchall()
        waiting = conn.execute("SELECT id FROM proposals WHERE status = 'awaiting'"
                               " ORDER BY rowid").fetchall()
        return {
            "today": business_today().strftime("%d %b %Y"),
            "orders": [dict(row) | {"paid": dollars(row["paid"])} for row in orders],
            "refunds": [{"order_id": r["order_id"], "amount": dollars(r["amount_cents"]),
                         "reason": r["reason"], "status": r["status"], "date": r["created_on"]}
                        for r in refunds],
            "tickets": [dict(row) for row in tickets],
            "attempts": [dict(row) for row in attempts],
            "waiting": [describe_proposal(conn, get_proposal(conn, row["id"]))
                        for row in waiting],
        }


@app.post("/api/chat")
def chat(body: ChatBody, sandbox: CurrentSandbox) -> dict:
    with sandbox.chat_lock:
        if sandbox.messages >= MAX_MESSAGES:
            raise HTTPException(429, "This demo has reached its message limit. Reset to go on.")
        sandbox.messages += 1
        with closing(connect(sandbox.path)) as conn:
            turn = run_turn(conn, sandbox.session, body.message, llm, business_today())
    return {"reply": turn.reply, "kind": turn.kind, "trace": turn.trace,
            "proposal_id": turn.proposal.id if turn.proposal else None}


@app.post("/api/approve")
def approve_proposal(body: ProposalBody, sandbox: CurrentSandbox) -> dict:
    return _act(sandbox, lambda conn: approve(conn, body.proposal_id, business_today(),
                                              get_backends(body.chaos)))


@app.post("/api/decline")
def decline_proposal(body: ProposalBody, sandbox: CurrentSandbox) -> dict:
    return _act(sandbox, lambda conn: decline(conn, body.proposal_id))


def _act(sandbox: Sandbox, action) -> dict:
    with closing(connect(sandbox.path)) as conn:
        proposal = action(conn)
    if proposal is None:
        raise HTTPException(404, "Unknown proposal")
    if proposal.status is not ProposalStatus.EXECUTING:  # a double click can arrive mid-way
        sandbox.session.record_approval_result(proposal)
    return {"status": proposal.status.value, "message": proposal.message}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
