"""python test_all.py [BASE_URL] [--night0-only]   (uses new session ids, safe to re-run)"""
import asyncio, copy, json, sys, time, uuid
import httpx
args = [a for a in sys.argv[1:] if not a.startswith("--")]
BASE = args[0].rstrip("/") if args else "http://127.0.0.1:8000"
N0 = json.load(open("Night_Watch_Night_0.json"))
bad = total = 0

def check(name, got, want):
    global bad, total
    total += 1
    if got != want:
        bad += 1; print(f"FAIL {name}\n   got  {got}\n   want {want}")

async def night0(c):
    sid = "T-" + uuid.uuid4().hex[:8]
    evs = [(dict(d["event"], session_id=sid), d) for d in N0["deliveries"]]
    def post(e): return c.post("/decide", json=e)
    async def verify(e, d, r):
        want, got = d["body"], r.json()
        check(f"n0 seq{e['seq']} status", r.status_code, d["status"])
        for k in ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"):
            if k in want: check(f"n0 seq{e['seq']} {k}", got.get(k), want[k])
    i = 0
    while i < len(evs):
        e, d = evs[i]
        if d["wave"] != "ooo":
            await verify(e, d, await post(e)); i += 1; continue
        grp = [x for x in evs[i:] if x[1].get("block") == d["block"] and x[1]["wave"] == "ooo"]
        order = N0["waves"][d["block"]]["order"]; grp.sort(key=lambda x: order.index(x[0]["seq"]))
        tasks = []
        for x in grp:
            tasks.append(asyncio.create_task(post(x[0]))); await asyncio.sleep(0.05)
        for x, t in zip(grp, tasks): await verify(*x, await t)
        i += len(grp)

CUST = N0["deliveries"][5]["event"]["customer"]
class B:
    """Builds one night using Night 0's rules."""
    def __init__(s, c, cap=5, bal=80000, rules=None):
        s.c, s.sid, s.cap, s.bal = c, "T-" + uuid.uuid4().hex[:8], cap, bal
        s.rules = rules or N0["deliveries"][4]["event"]["rules"]
    def ev(s, seq, type, **k):
        ts = f"2026-12-10T{22 + seq // 60:02d}:{seq % 60:02d}:00+06:00"
        e = dict(session_id=s.sid, seq=seq, ts=ts, received_at=ts, type=type)
        if type not in ("SESSION_START", "SESSION_END", "RULES_UPDATE", "ANALYST_VERDICT"): e["customer"] = CUST
        return {**e, **k}
    def tr(s, seq, amount=100, to="X-1", rail="NPSB", new=True, **k):
        return s.ev(seq, "TRANSFER", account_id="A-113", amount=amount, rail=rail, device_id="D", geo="Dhaka",
                    counterparty=dict(account_id=to, bank="B", name="N", first_seen=None if new else "2020-01-01"), **k)
    def start(s):
        return s.ev(1, "SESSION_START", config=dict(night_start="2026-12-10T22:00:00+06:00", night_end="2026-12-11T04:00:00+06:00",
            hold_capacity_per_hour=s.cap, gap_timeout_ms=1500, rules=s.rules,
            accounts=[dict(account_id="A-113", customer_id="C-113", balance=s.bal), dict(account_id="A-2", customer_id="C-2", balance=0)]))
    async def send(s, e): 
        r = await s.c.post("/decide", json=e); return r.status_code, r.json()

def login(b, n, ok=False): return b.ev(n, "LOGIN", device_id="D", geo="Dhaka", success=ok)

async def tests(c):
    check("unknown session", (await B(c).send(B(c).tr(2)))[1], {"error": "UNKNOWN_SESSION"})
    # validation; none of these may use up seq 2
    b = B(c); st = await b.send(b.start()); check("start", st[0], 200)
    ok = b.tr(2)
    def mut(path, v, drop=False):
        e = copy.deepcopy(ok); o = e
        for p in path[:-1]: o = o[p]
        if drop: del o[path[-1]]
        else: o[path[-1]] = v
        return e
    for e, code in [(mut(["amount"], True), "INVALID_FIELD"), (mut(["amount"], 0), "INVALID_FIELD"), (mut(["amount"], "5"), "INVALID_FIELD"),
                    (mut(["amount"], 1.5), "INVALID_FIELD"), (mut(["amount"], None), "MISSING_FIELD"), (mut(["geo"], 0, 1), "MISSING_FIELD"),
                    (mut(["rail"], "SWIFT"), "INVALID_FIELD"), (mut(["ts"], "2026-12-10 22:00"), "INVALID_FIELD"),
                    (mut(["counterparty", "first_seen"], 0, 1), "MISSING_FIELD"), (mut(["customer", "home_geo"], 0, 1), "MISSING_FIELD"),
                    (mut(["customer"], "x"), "INVALID_FIELD"), (mut(["type"], "FOO"), "UNKNOWN_TYPE"), (mut(["account_id"], "A-9"), "UNKNOWN_ACCOUNT"),
                    (mut(["rail"], "INTERNAL"), "UNKNOWN_ACCOUNT"), (mut(["memo"], 5), "INVALID_FIELD"), (mut(["seq"], None), "MISSING_FIELD")]:
        check(f"validation {code}", await b.send(e), (400, {"error": code}))
    for raw in (b"{bad", b"[]", b"\xff", b'{"a":NaN}'):
        r = await c.post("/decide", content=raw); check("malformed", (r.status_code, r.json()), (400, {"error": "MALFORMED_JSON"}))
    r1 = await b.send(dict(ok, memo=None, extra=1)); check("valid after invalid", (r1[0], r1[1]["balance_after"]), (200, 79900))
    check("duplicate", await b.send(dict(ok, memo=None, extra=1)), r1)
    check("mismatch", await b.send(dict(ok, amount=7)), (409, {"error": "PAYLOAD_MISMATCH"}))
    # gap: seq 3 lost, 4 waits ~1.5 s
    t = time.time(); r = await b.send(b.tr(4)); dt = time.time() - t
    check("gap wait", (r[0], 1.4 < dt < 5), (200, True))
    check("stale", await b.send(b.tr(3)), (409, {"error": "STALE_SEQ"}))
    # concurrency: 30 shuffled + duplicates, only as many as money allows
    b = B(c, bal=1000); await b.send(b.start())
    evs = [b.tr(i, 100) for i in range(2, 32)]; order = evs[::-1] + evs[:10]
    res = await asyncio.gather(*(b.send(e) for e in order))
    byseq = {e["seq"]: r for e, r in zip(order[:30], res[:30])}
    check("rush approvals", [s for s in sorted(byseq) if byseq[s][1]["decision"] == "APPROVE"], list(range(2, 12)))
    check("rush dups", res[30:], [byseq[e["seq"]] for e in evs[:10]])
    # ledger: hold, capacity, verdicts, freeze, internal
    b = B(c, cap=1); await b.send(b.start())
    await b.send(login(b, 2)); await b.send(login(b, 3)); await b.send(b.ev(4, "SIM_SWAP"))
    r = (await b.send(b.tr(5, 1000, "A-2", "INTERNAL", new=False)))[1]; check("hold", (r["decision"], r["balance_after"]), ("HOLD", 79000))
    r = (await b.send(b.tr(6, 1000, new=False)))[1]; check("capacity", (r["decision"], r["reason_codes"], r["matched_rules"], r["balance_after"]), ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R-ATO-03"], 78000))
    await b.send(b.ev(7, "ANALYST_VERDICT", ref_seq=5, verdict="FRAUD")); await b.send(b.ev(8, "ANALYST_VERDICT", ref_seq=5, verdict="FRAUD"))
    r = (await b.send(b.ev(9, "SALARY_CREDIT", account_id="A-113", amount=1, source="s")))[1]; check("release", r["balance_after"], 79001)
    r = (await b.send(b.tr(10, 5)))[1]
    check("freeze", (r["decision"], r["actions"], r["facts"].get("f.out_count_10m"), r["matched_rules"]), ("DECLINE", [{"type": "FREEZE", "account_id": "A-113"}], 2, ["R-ATO-02"]))
    check("facts after stop", r["facts"].get("f.failed_logins_45m"), 2)
    r = (await b.send(b.tr(11, 5)))[1]; check("frozen", r["reason_codes"], ["ACCOUNT_FROZEN"])
    r = (await b.send(b.ev(12, "SALARY_CREDIT", account_id="A-113", amount=1, source="s")))[1]; check("credit frozen", r["balance_after"], 79002)

async def main():
    async with httpx.AsyncClient(base_url=BASE, timeout=20) as c:
        check("health", (await c.get("/health")).json(), {"status": "ok"})
        await night0(c)
        if "--night0-only" not in sys.argv: await tests(c)
    print(f"{total - bad}/{total} checks passed"); sys.exit(bool(bad))
asyncio.run(main())
