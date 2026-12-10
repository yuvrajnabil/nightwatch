"""Pure, synchronous bank logic: validation, features, rule evaluation, money pipeline."""
import re
import unicodedata
from datetime import date, datetime

OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
IN_ = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY = OUT + IN_
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGES = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}


class Err(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status


# ---------------------------------------------------------------- validation
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+06:00", re.ASCII)


def v_str(v): return isinstance(v, str)
def is_int(v): return isinstance(v, int) and not isinstance(v, bool)
def v_pos(v): return is_int(v) and v > 0
def v_nn(v): return is_int(v) and v >= 0
def v_bool(v): return isinstance(v, bool)
def v_any(v): return True
def v_obj(v): return isinstance(v, dict)
def enum(s): return lambda v: isinstance(v, str) and v in s


def v_ts(v):
    if not (isinstance(v, str) and TS.fullmatch(v)):
        return False
    try:
        datetime.fromisoformat(v)
        return True
    except ValueError:
        return False


def v_date(v):
    if not (isinstance(v, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", v, re.ASCII)):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


CUSTOMER = {"id": v_str, "segment": enum(SEGMENTS), "age_band": enum(AGES),
            "account_age_days": v_nn, "last_active_days": v_nn,
            "avg_monthly_out": v_nn, "home_geo": v_str}
PAYEE = {"account_id": v_str, "bank": v_str, "name": v_str}
ACCOUNT = {"account_id": v_str, "customer_id": v_str, "balance": v_nn}
CONFIG = {"night_start": v_ts, "night_end": v_ts, "hold_capacity_per_hour": v_nn,
          "gap_timeout_ms": v_nn, "accounts": lambda v: isinstance(v, list), "rules": v_obj}
MERCHANT = {"id": v_str, "category": v_str, "country": v_str}
_money = {"customer": CUSTOMER, "account_id": v_str, "amount": v_pos}
TYPES = {
    "ANALYST_VERDICT": {"ref_seq": v_pos, "verdict": enum({"FRAUD", "LEGIT"})},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": PAYEE},
    "BILL_PAY": {**_money, "biller_category": v_str},
    "CARD_TXN": {**_money, "card_id": v_str, "merchant": MERCHANT,
                 "entry_mode": enum({"ONLINE", "POS"})},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": v_str, "new_device_id": v_str},
    "LOGIN": {"customer": CUSTOMER, "device_id": v_str, "geo": v_str, "success": v_bool},
    "MFS_CASHOUT": {**_money, "agent_id": v_str, "geo": v_str},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": v_str, "method": v_str},
    "REMITTANCE_IN": {**_money, "source_country": v_str},
    "RULES_UPDATE": {"rules": v_obj},
    "SALARY_CREDIT": {**_money, "source": v_str},
    "SESSION_END": {},
    "SESSION_START": {"config": CONFIG},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {**_money, "rail": enum(RAILS), "device_id": v_str, "geo": v_str,
                 "counterparty": PAYEE},
}


def check(obj, schema):
    for k, want in schema.items():
        v = obj.get(k)
        if v is None:
            raise Err("MISSING_FIELD")
        if isinstance(want, dict):
            if not isinstance(v, dict):
                raise Err("INVALID_FIELD")
            check(v, want)
        elif not want(v):
            raise Err("INVALID_FIELD")


def validate(e):
    """Everything that needs no session."""
    check(e, {"session_id": v_str, "seq": v_pos, "type": v_str})
    if e["type"] not in TYPES:
        raise Err("UNKNOWN_TYPE")
    check(e, {"ts": v_ts, "received_at": v_ts})
    if e["received_at"] < e["ts"]:
        raise Err("INVALID_FIELD")
    check(e, TYPES[e["type"]])
    if e["type"] == "TRANSFER":
        cp = e["counterparty"]
        if "first_seen" not in cp:
            raise Err("MISSING_FIELD")
        if cp["first_seen"] is not None and not v_date(cp["first_seen"]):
            raise Err("INVALID_FIELD")
    if e["type"] in ("TRANSFER", "MFS_CASHOUT"):
        if e.get("memo") is not None and not isinstance(e["memo"], str):
            raise Err("INVALID_FIELD")
    if e["type"] == "SESSION_START":
        for a in e["config"]["accounts"]:
            if not isinstance(a, dict):
                raise Err("INVALID_FIELD")
            check(a, ACCOUNT)


# ------------------------------------------------------------------ features
def get(e, path):
    for p in path.split("."):
        if not isinstance(e, dict):
            return None
        e = e.get(p)
    return e


class F:
    def __init__(self, agg, types, key, win=None, field=None, filt=None, inc=False, ftxt=""):
        self.agg, self.types, self.key, self.win = agg, types, key, win
        self.field, self.filt, self.inc, self.ftxt = field, filt, inc, ftxt

    def describe(self):
        d = {"count": "NUMBER of", "sum": "SUM of amount over", "max": "LARGEST amount among",
             "distinct": f"NUMBER OF DIFFERENT {self.field} among", "last": f"{self.field} of the LATEST",
             "mins": "WHOLE MINUTES SINCE the latest"}[self.agg]
        s = f"{d} earlier {'/'.join(self.types)}{self.ftxt} of the same {KEYNAME[self.key]}"
        if self.win:
            s += f" in the {self.win} minutes before this event"
            s += "; INCLUDING the current event" if self.inc else "; current event NOT counted"
        return s

    def value(self, hist, e, t):
        k = get(e, self.key)
        if k is None:
            return None
        rows = []
        for ht, h in reversed(hist):
            if self.win and ht < t - self.win * 60:
                break
            if self.ok(h, k):
                rows.append((ht, h))
                if self.agg in ("last", "mins"):
                    break
        if self.agg == "last":
            return get(rows[0][1], self.field) if rows else None
        if self.agg == "mins":
            return (t - rows[0][0]) // 60 if rows else None
        if self.inc and self.ok(e, k):
            rows.append((t, e))
        if self.agg == "count":
            return len(rows)
        vals = [v for v in (get(h, self.field or "amount") for _, h in rows) if v is not None]
        if self.agg == "sum":
            return sum(vals)
        if self.agg == "max":
            return max(vals) if vals else None
        return len({(type(v).__name__, v) for v in vals})

    def ok(self, h, k):
        return h["type"] in self.types and get(h, self.key) == k and (not self.filt or self.filt(h))


ACC, CUS, CARD, DEV, CP = "account_id", "customer.id", "card_id", "device_id", "counterparty.account_id"
KEYNAME = {ACC: "account", CUS: "customer", CARD: "card", DEV: "device", CP: "payee account"}
_T, _M, _C, _B, _L = ("TRANSFER",), ("MFS_CASHOUT",), ("CARD_TXN",), ("BILL_PAY",), ("LOGIN",)


def _fail(h): return h.get("success") is False
def _succ(h): return h.get("success") is True


FEATURES = {
    "f.agents_90m": F("distinct", _M, ACC, 90, "agent_id", inc=True),
    "f.bills_20m": F("count", _B, ACC, 20),
    "f.card_cnt_5m": F("count", _C, CARD, 5),
    "f.card_count_10m": F("count", _C, CARD, 10),
    "f.card_txn_15m": F("count", _C, CARD, 15),
    "f.card_30m": F("count", _C, CARD, 30),
    "f.card_max_120m": F("max", _C, CARD, 120, inc=True),
    "f.card_max_30m": F("max", _C, CARD, 30),
    "f.cash_count_60m": F("count", _M, CUS, 60),
    "f.cash_max_45m": F("max", _M, ACC, 45),
    "f.cashouts_10m": F("count", _M, ACC, 10),
    "f.cp_senders_30m": F("distinct", _T, CP, 30, ACC, inc=True),
    "f.senders_15m": F("distinct", _T, CP, 15, ACC, inc=True),
    "f.senders_to_cp_60m": F("distinct", _T, CP, 60, ACC, inc=True),
    "f.payers_60m": F("distinct", _T, CP, 60, ACC),
    "f.cust_amt_60m": F("sum", _T + _L, CUS, 60),
    "f.dev_big_60m": F("count", _T + _M, DEV, 60, filt=lambda h: h["amount"] >= 10000,
                       ftxt=" with amount at least 10000"),
    "f.dev_fail_30m": F("count", _L, DEV, 30, filt=_fail, ftxt=" that FAILED"),
    "f.dev_people_60m": F("distinct", _L + _T, DEV, 60, CUS),
    "f.devices_60m": F("distinct", _L, CUS, 60, DEV),
    "f.failed_25m": F("count", _L, CUS, 25, filt=_fail, ftxt=" that FAILED"),
    "f.last_memo": F("last", _T, ACC, field="memo"),
    "f.last_out_memo": F("last", _T + _M, ACC, field="memo"),
    "f.last_reset_method": F("last", ("PASSWORD_RESET",), CUS, field="method"),
    "f.new_device": F("last", ("DEVICE_CHANGE",), CUS, field="new_device_id"),
    "f.mins_since_device_change": F("mins", ("DEVICE_CHANGE",), CUS),
    "f.mins_since_fail": F("mins", _L, CUS, filt=_fail, ftxt=" that FAILED"),
    "f.mins_since_login": F("mins", _L, CUS, filt=_succ, ftxt=" that SUCCEEDED"),
    "f.mins_since_out": F("mins", OUT, ACC),
    "f.mins_since_reset": F("mins", ("PASSWORD_RESET",), CUS),
    "f.mins_since_sim_swap": F("mins", ("SIM_SWAP",), CUS),
    "f.out_cnt_60m": F("count", OUT, ACC, 60),
    "f.out_new_sum_90m": F("sum", _T, ACC, 90, filt=lambda h: get(h, "counterparty.first_seen") is None,
                           ftxt=" to a never-before-paid payee"),
    "f.out_sum_30m_inc": F("sum", OUT, ACC, 30, inc=True),
    "f.small_card_10m": F("count", _C, CARD, 10, filt=lambda h: h["amount"] <= 100,
                          ftxt=" with amount at most 100"),
    "f.tr_max_60m": F("max", _T, ACC, 60),
}
for n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{n}m"] = F("count", _L, CUS, n, filt=_fail, ftxt=" that FAILED")
for n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{n}m"] = F("count", OUT, ACC, n)
for n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{n}m"] = F("sum", OUT, ACC, n)

BUILTINS = {
    "account.balance": "what the customer could still spend just before this event",
    "txn.hour": "the Dhaka clock hour of this event, 0-23",
    "txn.geo_is_home": "boolean: event made in the customer's home city/district",
    "txn.amount_pct_of_monthly_avg": "amount as a percent of the customer's average monthly outgoing amount",
    "counterparty.is_new": "boolean: a transfer to a payee this customer has never paid before",
    "counterparty.first_seen_days": "days since the customer first paid this payee",
    "counterparty.confirmed_fraud": "boolean: analysts confirmed this payee as a fraudster",
    "counterparty.mins_since_beneficiary_add": "minutes since this customer last added this payee as beneficiary",
}


# ------------------------------------------------------------ rule evaluation
def jtype(v):
    if isinstance(v, bool): return "b"
    if isinstance(v, (int, float)): return "n"
    if isinstance(v, str): return "s"
    return None  # null / object / array: no operator accepts it


def norm(s): return unicodedata.normalize("NFC", s).lower()


def leaf(op, f, v):
    if op == "is_missing":
        return f is None
    t = jtype(f)
    if t is None:
        return False
    if op in ("eq", "neq"):
        return jtype(v) == t and ((f == v) == (op == "eq"))
    if op in ("gt", "gte", "lt", "lte"):
        if t != "n" or jtype(v) != "n":
            return False
        return {"gt": f > v, "gte": f >= v, "lt": f < v, "lte": f <= v}[op]
    if not isinstance(v, list):
        return False
    if op in ("in", "not_in"):
        return any(jtype(x) == t and x == f for x in v) == (op == "in")
    if op == "contains_any":
        return t == "s" and any(isinstance(x, str) and norm(x) in norm(f) for x in v)
    return False


def evaluate(c, fact):
    if "all" in c: return all(evaluate(x, fact) for x in c["all"])
    if "any" in c: return any(evaluate(x, fact) for x in c["any"])
    if "not" in c: return not evaluate(c["not"], fact)
    return leaf(c["op"], fact(c["fact"]), c.get("value"))


def facts_in(c):
    for k in ("all", "any"):
        if k in c:
            for x in c[k]:
                yield from facts_in(x)
            return
    if "not" in c:
        yield from facts_in(c["not"])
    else:
        yield c["fact"]


def epoch(ts): return int(datetime.fromisoformat(ts).timestamp())


ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
RANK = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


class Night:
    """State of one session. `process` must be called in seq order."""

    def __init__(self, config):
        self.bal = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.cap = config["hold_capacity_per_hour"]
        self.rules, self.default = [], config["rules"].get("default") or {"decision": "APPROVE", "reason": "NONE"}
        self.hist, self.frozen, self.fraud_payees = [], set(), set()
        self.held = {}          # dhaka hour -> number of holds
        self.open_holds = {}    # seq -> event
        self.by_seq = {}        # seq -> processed event

    def check_accounts(self, e):
        if e["type"] in MONEY and e["account_id"] not in self.bal:
            raise Err("UNKNOWN_ACCOUNT")
        if e["type"] == "TRANSFER" and e["rail"] == "INTERNAL" and e["counterparty"]["account_id"] not in self.bal:
            raise Err("UNKNOWN_ACCOUNT")

    def set_rules(self, rules, default):
        self.rules = sorted(rules, key=lambda r: (r["priority"], r["id"]))
        self.default = default

    def process(self, e):
        r = self._money(e) if e["type"] in MONEY else self._other(e)
        self.hist.append((epoch(e["ts"]), e))
        self.by_seq[e["seq"]] = e
        return r

    def _other(self, e):
        if e["type"] == "ANALYST_VERDICT":
            ref, fraud = e["ref_seq"], e["verdict"] == "FRAUD"
            held = self.open_holds.pop(ref, None)
            if held:
                if fraud:
                    self.bal[held["account_id"]] += held["amount"]
                else:
                    self._credit_internal(held)
            o = self.by_seq.get(ref)
            if fraud and o and o["type"] == "TRANSFER":
                self.fraud_payees.add(o["counterparty"]["account_id"])
        return dict(ACK)

    def _credit_internal(self, e):
        if e["type"] == "TRANSFER" and e["rail"] == "INTERNAL":
            self.bal[e["counterparty"]["account_id"]] += e["amount"]

    def _builtin(self, name, e, t):
        if name == "account.balance": return self.bal[e["account_id"]]
        if name == "txn.hour": return int(e["ts"][11:13])
        if name == "txn.geo_is_home":
            return None if e.get("geo") is None else e["geo"] == e["customer"]["home_geo"]
        if name == "txn.amount_pct_of_monthly_avg":
            return e["amount"] * 100 // max(1, e["customer"]["avg_monthly_out"])
        if e["type"] != "TRANSFER":
            return None
        cp = e["counterparty"]
        if name == "counterparty.is_new": return cp["first_seen"] is None
        if name == "counterparty.confirmed_fraud": return cp["account_id"] in self.fraud_payees
        if name == "counterparty.first_seen_days":
            if cp["first_seen"] is None: return None
            return (date.fromisoformat(e["ts"][:10]) - date.fromisoformat(cp["first_seen"])).days
        for ht, h in reversed(self.hist):  # mins_since_beneficiary_add
            if h["type"] == "BENEFICIARY_ADD" and h["customer"]["id"] == e["customer"]["id"] \
                    and h["beneficiary"]["account_id"] == cp["account_id"]:
                return (t - ht) // 60
        return None

    def _money(self, e):
        acc, amt = e["account_id"], e["amount"]

        def resp(dec, reasons, why, matched=(), actions=(), facts=None):
            return {"decision": dec, "reason_codes": list(reasons), "matched_rules": list(matched),
                    "actions": list(actions), "balance_after": self.bal[acc], "facts": facts or {},
                    "explanation": why}

        if e["type"] in IN_:
            self.bal[acc] += amt
            return resp("APPROVE", ["NONE"], f"APPROVE: {amt} Taka credited to {acc}.")
        if acc in self.frozen:
            return resp("DECLINE", ["ACCOUNT_FROZEN"], f"DECLINE: account {acc} is frozen.")
        if self.bal[acc] < amt:
            return resp("DECLINE", ["INSUFFICIENT_FUNDS"],
                        f"DECLINE: available balance {self.bal[acc]} is lower than {amt}.")

        t, cache = epoch(e["ts"]), {}

        def fact(name):
            if name not in cache:
                if name in FEATURES: cache[name] = FEATURES[name].value(self.hist, e, t)
                elif name in BUILTINS: cache[name] = self._builtin(name, e, t)
                elif name.startswith("event."): cache[name] = get(e, name[6:])
                else: cache[name] = None
            return cache[name]

        live = [r for r in self.rules if r["enabled"]]
        facts = {n: fact(n) for r in live for n in facts_in(r["when"]) if n in FEATURES or n in BUILTINS}
        matched = []
        for r in live:
            if evaluate(r["when"], fact):
                matched.append(r)
                if r["stop"]:
                    break
        ids = [r["id"] for r in matched]
        if matched:
            # ASSUMPTION (not stated in the PDFs): the strictest matched decision wins, and
            # reasons of all matched rules are listed in evaluation order, without duplicates/NONE.
            dec = max((r["then"]["decision"] for r in matched), key=RANK.get)
            reasons = list(dict.fromkeys(r["then"]["reason"] for r in matched if r["then"]["reason"] != "NONE")) or ["NONE"]
        else:
            dec, reasons = self.default["decision"], [self.default["reason"]]

        why = f"{' + '.join(ids) or 'no rule matched (default)'} -> {dec} ({', '.join(reasons)}); facts: " + \
              (", ".join(f"{k}={v}" for k, v in facts.items()) or "none")
        hour = e["ts"][:13]
        if dec == "HOLD":
            if self.held.get(hour, 0) >= self.cap:
                dec, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                why += "; analyst capacity for this hour is used up, so approved"
            else:
                self.held[hour] = self.held.get(hour, 0) + 1
        actions = []
        if dec == "DECLINE":
            if any(r["then"]["decision"] == "DECLINE" and r["then"]["freeze"] for r in matched):
                actions = [{"type": "FREEZE", "account_id": acc}]
                self.frozen.add(acc)
                why += f"; account {acc} frozen"
        else:
            self.bal[acc] -= amt
            if dec == "APPROVE":
                self._credit_internal(e)
            else:
                self.open_holds[e["seq"]] = e
        return resp(dec, reasons, why, ids, actions, facts)
