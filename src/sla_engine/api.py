"""HTTP API.

    python -m sla_engine.api --db sla.db --port 8000

Runs the API plus one background worker on the system clock, with logging mock
notifiers (nothing leaves the machine unless --chat-webhook-url is given).
"""

from __future__ import annotations

import argparse
import logging
import threading
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, Field

from . import metrics
from .clocks import SystemClock
from .engine import Engine, NotFound, NotPermitted, UnknownTicket
from .notifiers import ChatWebhookNotifier, LoggingNotifier
from .policy import load_policy
from .rules import EVENT_TYPES, BadEvent, Event, InvalidTransition
from .worker import Worker

EventType = Literal[EVENT_TYPES]  # type: ignore[valid-type]


class EventIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=200, description="Unique per event; resends are ignored")
    ticket_id: str = Field(min_length=1, max_length=200)
    type: EventType
    at: AwareDatetime = Field(description="When it happened at the source, with a UTC offset")
    priority: str | None = None
    tier: str | None = None
    team: str | None = None
    assignee: str | None = None


class IngestOut(BaseModel):
    outcome: Literal["applied", "duplicate"]
    ticket_id: str
    status: str | None
    exceptions: list[str]


class AckIn(BaseModel):
    by: str = Field(min_length=1, max_length=200)


def create_app(engine: Engine, *, background_worker_interval_s: float | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = threading.Event()
        thread = None
        if background_worker_interval_s is not None:
            worker = Worker(engine, "api-worker")
            thread = threading.Thread(target=worker.run_forever, args=(stop, background_worker_interval_s), daemon=True)
            thread.start()
        yield
        stop.set()
        if thread is not None:
            thread.join(timeout=5)

    app = FastAPI(title="SLA escalation engine", version="0.1.0", lifespan=lifespan)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.post("/events", response_model=IngestOut)
    def ingest(body: EventIn) -> IngestOut:
        try:
            result = engine.ingest(Event(**body.model_dump()))
        except UnknownTicket as exc:
            raise HTTPException(404, str(exc)) from exc
        except InvalidTransition as exc:
            raise HTTPException(409, str(exc)) from exc
        except BadEvent as exc:
            raise HTTPException(422, str(exc)) from exc
        return IngestOut(**result.__dict__)

    @app.get("/tickets/at-risk")
    def at_risk(threshold: float = Query(0.75, ge=0, le=10)) -> list[dict]:
        return engine.at_risk(threshold)

    @app.get("/tickets/{ticket_id}")
    def ticket(ticket_id: str) -> dict:
        try:
            return engine.ticket_view(ticket_id)
        except UnknownTicket as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/escalations")
    def escalations(ticket_id: str | None = None) -> list[dict]:
        return engine.escalations(ticket_id)

    @app.post("/escalations/{escalation_id}/acknowledge")
    def acknowledge(escalation_id: int, body: AckIn) -> dict:
        try:
            return engine.acknowledge(escalation_id, body.by)
        except NotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except NotPermitted as exc:
            raise HTTPException(403, str(exc)) from exc

    @app.post("/worker/tick")
    def tick() -> dict:
        return engine.tick("api-manual")

    @app.get("/metrics")
    def get_metrics() -> dict:
        return metrics.compute(engine.db)

    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(prog="python -m sla_engine.api")
    parser.add_argument("--db", default="sla.db")
    parser.add_argument("--policy", help="policy YAML (default: the bundled example)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--tick-seconds", type=float, default=15.0)
    parser.add_argument(
        "--chat-webhook-url", help="post chat notifications to this Slack-style webhook instead of logging them"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    chat = ChatWebhookNotifier(args.chat_webhook_url) if args.chat_webhook_url else LoggingNotifier()
    engine = Engine(args.db, load_policy(args.policy), SystemClock(), {"chat": chat, "email": LoggingNotifier()})
    uvicorn.run(create_app(engine, background_worker_interval_s=args.tick_seconds), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
