"""HTTP layer + per-night ordering. Single process, single event loop: no locks needed."""
import asyncio
import json
import logging
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from compiler import compile_ruleset
from engine import Err, Night, validate

log = logging.getLogger("nightwatch")
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
app = FastAPI()
sessions = {}
SLACK = 1.0  # seconds on top of gap_timeout_ms, for slow networks (a late copy comes >= 4 s after)


class Session:
    def __init__(self, first):
        cfg = first["config"]
        self.night = Night(cfg)
        self.gap = cfg["gap_timeout_ms"] / 1000 + SLACK
        self.next = 1
        self.seen = {}      # seq -> (canonical payload, future with (status, body))
        self.pending = {}   # seq -> (event, future, arrival, compile task or None)
        self.timer = None

    def accept(self, e, canon):
        seq = e["seq"]
        if seq in self.seen:
            old, fut = self.seen[seq]
            if old != canon:
                raise Err("PAYLOAD_MISMATCH", 409)
            return fut
        if seq < self.next:
            raise Err("STALE_SEQ", 409)
        fut = asyncio.get_running_loop().create_future()
        task = None
        rs = e["config"]["rules"] if e["type"] == "SESSION_START" else e.get("rules") if e["type"] == "RULES_UPDATE" else None
        if rs is not None:
            # Start compiling on arrival, before this event's turn comes.
            task = asyncio.ensure_future(compile_ruleset(rs))
            task.add_done_callback(lambda _: self.drain())
        self.seen[seq] = (canon, fut)
        self.pending[seq] = (e, fut, time.monotonic(), task)
        self.drain()
        return fut

    def drain(self):
        while self.next in self.pending:
            e, fut, _, task = self.pending[self.next]
            if task and not task.done():
                self._cancel()      # busy, not a gap: compile's callback resumes us
                return
            del self.pending[self.next]
            self.next += 1
            fut.set_result(self.run(e, task))
        self._cancel()
        if self.pending:
            # A gap. Wait gap_timeout from the arrival of the first event behind it.
            due = self.pending[min(self.pending)][2] + self.gap
            self.timer = asyncio.get_running_loop().call_later(max(0, due - time.monotonic()), self.give_up)

    def give_up(self):
        self.timer = None
        if self.pending:
            self.next = min(self.pending)
            self.drain()

    def _cancel(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def run(self, e, task):
        try:
            if task:
                exc = task.exception()
                if exc:
                    log.error("COMPILE FAILED session=%s seq=%s: %r", e["session_id"], e["seq"], exc)
                    self.night.process(e)
                    return 422, {"error": "COMPILATION_FAILED"}
                rs = e["config"]["rules"] if e["type"] == "SESSION_START" else e["rules"]
                self.night.set_rules(task.result(), rs["default"])
            return 200, self.night.process(e)
        except Exception:
            log.exception("processing failed session=%s seq=%s", e.get("session_id"), e.get("seq"))
            return 500, {"error": "INTERNAL"}


def _no_const(_):
    raise ValueError("NaN/Infinity is not JSON")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    try:
        try:
            e = json.loads((await request.body()).decode("utf-8"), parse_constant=_no_const)
        except (ValueError, RecursionError):
            raise Err("MALFORMED_JSON")
        if not isinstance(e, dict):
            raise Err("MALFORMED_JSON")
        validate(e)
        s = sessions.get(e["session_id"])
        if s is None:
            if e["type"] != "SESSION_START":
                raise Err("UNKNOWN_SESSION")
            if e["seq"] != 1:
                raise Err("INVALID_FIELD")
            s = sessions[e["session_id"]] = Session(e)
        s.night.check_accounts(e)
        fut = s.accept(e, json.dumps(e, sort_keys=True))
    except Err as x:
        return JSONResponse({"error": x.code}, x.status)
    status, body = await asyncio.shield(fut)
    return JSONResponse(body, status)
