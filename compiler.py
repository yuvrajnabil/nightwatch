"""English rule text -> exact rule. LLM first, checked hard; small hand-written parser as fallback."""
import asyncio
import json
import logging
import os
import re
import time

import httpx

from engine import AGES, BUILTINS, FEATURES, RAILS, SEGMENTS, TYPES, jtype

log = logging.getLogger("nightwatch.compiler")
BUDGET = float(os.getenv("LLM_BUDGET_S", "5.0"))   # total seconds for a ruleset
TRY = float(os.getenv("LLM_TRY_S", "3.0"))         # seconds for one request

GROQ_MODELS = os.getenv("GROQ_MODELS", "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3.8-27b")
PROVIDERS = []
if os.getenv("GROQ_API_KEY"):
    # Each model has its own rate limit: when one is used up, the next takes over.
    PROVIDERS += [{"url": "https://api.groq.com/openai/v1", "key": os.environ["GROQ_API_KEY"].strip(), "model": m.strip()}
                  for m in GROQ_MODELS.split(",") if m.strip()]
for _p in (("LLM2_",) if PROVIDERS else ("LLM_", "LLM2_")):
    if os.getenv(_p + "API_KEY") and os.getenv(_p + "BASE_URL") and os.getenv(_p + "MODEL"):
        PROVIDERS += [{"url": os.environ[_p + "BASE_URL"].rstrip("/"), "key": os.environ[_p + "API_KEY"].strip(), "model": m.strip()}
                      for m in os.environ[_p + "MODEL"].split(",")]
if not PROVIDERS:
    log.warning("No GROQ_API_KEY (or LLM_*) set: only the small fallback parser is active")

EVENT_FIELDS = {
    "event.type": "event type: " + ", ".join(TYPES),
    "event.amount": "amount in Taka", "event.account_id": "customer's own account",
    "event.customer.id": "customer id", "event.customer.segment": "customer segment: " + "/".join(sorted(SEGMENTS)),
    "event.customer.age_band": "age band: " + " ".join(sorted(AGES)),
    "event.customer.account_age_days": "days since the customer's account was opened",
    "event.customer.last_active_days": "days since customer was last active before tonight",
    "event.customer.avg_monthly_out": "average monthly outgoing amount",
    "event.customer.home_geo": "customer's usual city/district", "event.geo": "where this event was made",
    "event.device_id": "device used", "event.rail": "transfer rail: NPSB/BEFTN/RTGS/INTERNAL",
    "event.memo": "memo / free text written on this transfer or cash-out",
    "event.counterparty.account_id": "payee's account", "event.counterparty.bank": "payee's bank",
    "event.counterparty.name": "payee's name", "event.counterparty.first_seen": "date customer first paid this payee",
    "event.agent_id": "MFS agent", "event.card_id": "card used", "event.merchant.id": "merchant",
    "event.merchant.category": "what the merchant sells", "event.merchant.country": "merchant's country",
    "event.entry_mode": "card entry mode ONLINE/POS", "event.biller_category": "kind of bill",
    "event.source": "who paid the salary", "event.source_country": "where the remittance came from",
    "event.success": "boolean: login worked", "event.old_device_id": "device before the change",
    "event.new_device_id": "device after the change", "event.method": "password reset method",
    "event.beneficiary.account_id": "account saved as payee", "event.beneficiary.bank": "saved payee's bank",
    "event.beneficiary.name": "saved payee's name", "event.ref_seq": "event the verdict is about",
    "event.verdict": "FRAUD/LEGIT",
}
KNOWN = set(EVENT_FIELDS) | set(BUILTINS) | set(FEATURES)
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
ENUMS = set(TYPES) | SEGMENTS | AGES | RAILS | {"ONLINE", "POS", "FRAUD", "LEGIT"}

SYSTEM = """You translate spoken English bank fraud rules into exact JSON. Output only one JSON object with one entry per rule, keyed by rule number, no prose, no code fence:
{"1": <condition>, "2": <condition>}
condition = {"fact":F,"op":O,"value":V} | {"all":[...]} | {"any":[...]} | {"not":condition}
Ops: eq neq gt gte lt lte in not_in contains_any is_missing (is_missing uses value null).

CONVENTIONS
- "X or more"/"at least X" = gte; "X or less"/"no more than X" = lte; "more than X" = gt; "less than X" = lt.
- "is not equal to"/"is something other than" = neq. "is one of" = in, "is none of" = not_in, ALWAYS with a list even for one element. "contains any of these, ignoring case" = contains_any with a list.
- "is missing or null" = is_missing. "it is not the case that ..." = ONE {"not": ...} around the whole group it covers.
- "both..and", "all of these", "three things:" = all. "either..or", "any one of these" = any. Keep the nesting exactly as said. Empty list = []; empty group: {"all":[]} always true, {"any":[]} never true.
- Copy numbers and quoted strings exactly (Bangla, case, spaces), keep the order. Keep the named type: "the number 1" -> 1, 'the string "7000"' -> "7000", true/false -> booleans, null -> null. Never correct a type even if it looks like a mistake.
- Plain words for an enum become its exact value: "elderly customers" -> segment ELDERLY; "aged 60 or more" -> age_band eq "60+"; "sent by RTGS" -> rail RTGS.
- "A transfer to a payee never paid before" is the single leaf counterparty.is_new eq true: do NOT add an event.type leaf. Add an event.type leaf only when the rule states an event type as its own condition.
- Encode every part of the condition and nothing else. Ignore the outcome (approve/hold/decline, reason, freeze, further rules).
- Use ONLY keywords below. The kind of event, the shared key (account/customer/card/device/payee), the window in minutes and whether the current event is included must ALL fit. If the text mentions something no keyword fits (a risk score, a window that is not listed), use fact "undefined.<short_name>" with the op and value said. Some keywords differ ONLY in whether the current event counts (f.payers_60m excludes it, f.senders_to_cp_60m includes it; f.out_sum_30m excludes it, f.out_sum_30m_inc includes it): "not counting this one"/"earlier" = excludes, "counting/including this one" = includes. Never substitute a similar keyword; but check the list twice before using undefined, most rules are fully defined. "The account/customer has sent/made N or more outgoing payments in the W minutes before" is f.out_count_Wm whenever that is listed.

KEYWORDS
"""


def system_prompt(texts):
    """Only features whose window the texts mention (no other can be right): small prompt, fewer mistakes."""
    n = set().union(*(nums(t) for t in texts))
    feats = {k: f for k, f in FEATURES.items() if not f.win or f.win in n}
    return SYSTEM + "\n".join(f"{k}: {v}" for k, v in {**EVENT_FIELDS, **BUILTINS}.items()) + "\n" + \
        "\n".join(f"{k}: {f.describe()}" for k, f in feats.items())


EX_Q = """RULE 1: If it's a transfer to a payee they have never paid before, and either the amount is 50000 Taka or more or the merchant's category is one of these: "GROCERY", then decline it as an account takeover, and don't check any further rules.
RULE 2: Hold it as card testing and keep checking the rest, if it is not the case that all of these are true: the customer's risk score is more than 7, the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one is less than 3 and the number of failed logins of the customer in the 35 minutes before this event is more than 4."""
EX_A = {"1": {"all": [{"fact": "counterparty.is_new", "op": "eq", "value": True},
                      {"any": [{"fact": "event.amount", "op": "gte", "value": 50000}, {"fact": "event.merchant.category", "op": "in", "value": ["GROCERY"]}]}]},
        "2": {"not": {"all": [{"fact": "undefined.risk_score", "op": "gt", "value": 7}, {"fact": "f.out_count_10m", "op": "lt", "value": 3}, {"fact": "undefined.failed_logins_35m", "op": "gt", "value": 4}]}}}


class CompileError(Exception):
    pass


# ------------------------------------------------ outcome: fixed words, so regex
REASONS = {"account takeover": "ACCOUNT_TAKEOVER", "mule activity": "MULE_ACTIVITY",
           "social engineering scam": "SOCIAL_ENGINEERING_SCAM", "card testing": "CARD_TESTING",
           "dormant reactivation": "DORMANT_REACTIVATION", "no fraud reason": "NONE"}


def plain(text):
    """Text without quoted values, lower-cased, plain apostrophes."""
    return re.sub(r'"[^"]*"|“[^”]*”', '""', text).replace("’", "'").lower()


def outcome(text):
    p = plain(text)
    dec = {m[:4] for m in re.findall(r"\b(?:approv|decline|declining|hold|held)\w*", p)}
    dec = {{"appr": "APPROVE", "decl": "DECLINE"}.get(d, "HOLD") for d in dec}
    if len(dec) > 1:  # e.g. "cardholder"-like noise: keep only "<verb> it"
        dec = {{"approve": "APPROVE", "decline": "DECLINE", "hold": "HOLD"}[d]
               for d in re.findall(r"\b(approve|decline|hold) (?:it|this|the)\b", p)}
    reason = {v for k, v in REASONS.items() if k in p}
    if len(reason) > 1:
        reason = {v for k, v in REASONS.items() if re.search(r"\b(?:as (?:an? )?|with )" + k, p)}
    go, stop = bool(re.search(r"check\w* the rest", p)), bool(re.search(r"further rules?", p))
    if len(dec) != 1 or len(reason) != 1 or go == stop:
        raise CompileError(f"unclear outcome {dec} {reason} stop={stop} go={go}: {text}")
    d = dec.pop()
    return {"then": {"decision": d, "reason": reason.pop(), "freeze": d == "DECLINE" and bool(re.search(r"\bfreez", p))}, "stop": stop}


# ------------------------------------------------ checks on a compiled condition
def nums(s): return {int(x) for x in re.findall(r"(?<![\w.])-?\d+", s)}


TWINS = {"f.payers_60m": "f.senders_to_cp_60m", "f.out_sum_30m": "f.out_sum_30m_inc"}
TWINS.update({v: k for k, v in TWINS.items()})


def counts_current(text):
    """True: current event included; False: excluded; None: not said clearly."""
    p = plain(text)
    no = re.search(r"\b(not|without|excluding|never|isn't|doesn't|except)\b[^.;]{0,20}(count|includ|this (one|event|transfer|payment)|current)", p) is not None
    yes = re.search(r"(?<!not )(?<!without )\b(includ\w*|counting|plus|together with)( \w+)? (this|the current)\b|\b(this|current) (one|event|transfer|payment) (too|included|as well|also)", p) is not None
    return None if no == yes else yes


def verify(c, text):
    """Raise CompileError if impossible; return soft warnings."""
    used, warn, in_text = set(), [], nums(text)

    def val(v):
        if jtype(v) == "n":
            used.add(v)
            if v not in in_text:
                raise CompileError(f"the number {v} is not in the text")
        elif isinstance(v, str) and v not in ENUMS and v not in text:
            raise CompileError(f"the value {v!r} is not in the text")

    def walk(c, depth=0):
        if not isinstance(c, dict) or depth > 8:
            raise CompileError("bad condition")
        for k in ("all", "any"):
            if k in c:
                if not isinstance(c[k], list) or len(c) != 1:
                    raise CompileError("bad group")
                for x in c[k]:
                    walk(x, depth + 1)
                return
        if "not" in c:
            return walk(c["not"], depth + 1)
        f, op = c.get("fact"), c.get("op")
        if not isinstance(f, str) or op not in OPS:
            raise CompileError(f"bad leaf {c}")
        if f not in KNOWN and not f.startswith("undefined."):
            raise CompileError(f"unknown keyword {f}; use the table or undefined.*")
        feat = FEATURES.get(f)
        if feat and feat.win:
            used.add(feat.win)
            if feat.win not in in_text:
                raise CompileError(f"{f} has a {feat.win}-minute window but the text does not say {feat.win}")
        if f.startswith("undefined."):
            if "f." + f[10:] in FEATURES or f[10:] in KNOWN:
                raise CompileError(f"{f}: the table does define this; use its keyword")
            near = [k for k, x in FEATURES.items() if x.win in in_text]
            if near:  # no feature has this window -> surely undefined, no need to ask twice
                warn.append(f"{f}: look again whether one of these fits: {', '.join(near)}")
            used.update(int(x) for x in re.findall(r"\d+", f))
        if f in ("f.dev_big_60m", "f.small_card_10m"):
            used.add(10000 if f == "f.dev_big_60m" else 100)
        if f in TWINS and counts_current(text) is not None and feat.inc != counts_current(text):
            warn.append(f"{f} {'INCLUDES' if feat.inc else 'does NOT include'} the current event, but the text seems to say otherwise: use {TWINS[f]} if so")
        v = c.get("value")
        if op in ("in", "not_in", "contains_any") and not isinstance(v, list):
            raise CompileError(f"{op} needs a list")
        for x in v if isinstance(v, list) else [v]:
            val(x)
            if isinstance(x, str):
                used.update(nums(x))

    walk(c)
    bare = re.sub(r'"[^"]*"|“[^”]*”', " ", text)
    left = {abs(n) for n in nums(bare)} - {abs(n) for n in used} - ({18, 25, 26, 35, 36, 45, 46, 59, 60} if "age" in bare else set())
    if left:
        warn.append(f"numbers in the text that you did not use: {sorted(left)}")
    return warn


# ------------------------------------------------ LLM
_client = None


class Busy(Exception):
    """Rate limited or unavailable: leave this model alone for a while."""


def pick(tried):
    now = time.monotonic()
    ready = [p for p in PROVIDERS if p.get("until", 0) <= now]
    if not ready:
        return min(PROVIDERS, key=lambda p: p["until"])
    return min(ready, key=lambda p: (tried.get(id(p), 0), PROVIDERS.index(p)))


def extras(p):
    if p.get("plain"):
        return {}
    x = {"temperature": 0}
    if "gpt-oss" in p["model"]:
        x["reasoning_effort"] = os.getenv("LLM_REASONING", "low")
    elif "qwen3" in p["model"]:
        x["reasoning_effort"] = "none"
    return x


async def ask(p, messages):
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=BUDGET, limits=httpx.Limits(max_connections=60))
    hdr = {"Authorization": "Bearer " + p["key"]}
    for _ in range(2):
        body = {"model": p["model"], "messages": messages, "max_completion_tokens": 2000, **extras(p)}
        r = await _client.post(p["url"] + "/chat/completions", json=body, headers=hdr)
        if r.status_code != 400 or p.get("plain"):
            break
        p["plain"] = True  # this model refuses the extra settings
    if r.status_code != 200:
        wait = {401: 600, 403: 600, 404: 600}.get(r.status_code, 2)
        if r.status_code in (413, 429):
            try:
                wait = min(60, max(1, float(r.headers.get("retry-after", 10))))
            except ValueError:
                wait = 10
        p["until"] = time.monotonic() + wait
        raise Busy(f"HTTP {r.status_code} from {p['model']}: {r.text[:300]}")
    s = re.sub(r"<think>.*?</think>", "", r.json()["choices"][0]["message"].get("content") or "", flags=re.S)
    try:
        return json.JSONDecoder().raw_decode(s[s.index("{"):])[0]
    except ValueError as x:
        raise CompileError(f"{p['model']} did not return JSON: {s[:200]!r}") from x


def shape(c):
    """Comparable form: order inside all/any does not matter."""
    for k in ("all", "any"):
        if k in c:
            return k + str(sorted(shape(x) for x in c[k]))
    if "not" in c:
        return "not" + shape(c["not"])
    return json.dumps([c["fact"], c["op"], c.get("value")], ensure_ascii=False)


async def llm_conditions(texts):
    """One request for all rules of a ruleset; retries only those that fail a check. {text: condition}"""
    loop = asyncio.get_running_loop()
    end, good, soft, hints, tried = loop.time() + BUDGET, {}, {}, {}, {}
    for _ in range(2 * len(PROVIDERS) + 1):
        todo = [t for t in texts if t not in good]
        left = end - loop.time()
        if not todo or left < 0.3:
            break
        p = pick(tried)
        tried[id(p)] = tried.get(id(p), 0) + 1
        q = "\n".join(f"RULE {i}: {t}" + (f"\n(Note for rule {i}: an earlier answer was rejected: {hints[t]})" if t in hints else "")
                      for i, t in enumerate(todo, 1))
        msgs = [{"role": "system", "content": system_prompt(todo)}, {"role": "user", "content": EX_Q},
                {"role": "assistant", "content": json.dumps(EX_A)}, {"role": "user", "content": q}]
        try:
            ans = await asyncio.wait_for(ask(p, msgs), min(TRY, left))
        except Exception as x:
            log.warning("LLM try failed (%s): %s", p["model"], x or type(x).__name__)
            continue
        for i, t in enumerate(todo, 1):
            c = ans.get(str(i)) if isinstance(ans, dict) else None
            if isinstance(c, dict) and set(c) == {"when"}:
                c = c["when"]
            if isinstance(c, dict) and c.get("op") == "is_missing":
                c.setdefault("value", None)
            try:
                warn = verify(c, t)
                try:  # independent second opinion, when the strict hand-written parser can read it
                    if shape(rule_based_condition(t)) != shape(c):
                        warn = warn + ["check every keyword, operator, number and the and/or grouping again"]
                except CompileError:
                    pass
            except Exception as x:
                hints[t] = str(x)
                log.warning("rejected (%s): %s | %s", p["model"], x, json.dumps(c, ensure_ascii=False)[:400])
                continue
            if not warn or soft.get(t) == c:
                good[t] = c
            else:
                soft[t] = c
                log.warning("unsure (%s): %s | %s", p["model"], warn, json.dumps(c, ensure_ascii=False)[:400])
                hints[t] = "; ".join(warn)
    return {**soft, **good}


# ------------------------------------------------ small fallback parser (simple sentences only)
CMP = [("gte", r"at least (\d+)|(\d+)(?: taka| minutes?| times?| days?)?(?: ago)? or more"),
       ("lte", r"no more than (\d+)|at most (\d+)|(\d+)(?: taka| minutes?| times?| days?)?(?: ago)? or less"),
       ("gt", r"more than (\d+)"), ("lt", r"less than (\d+)"), ("neq", r"not equal to (\d+)"),
       ("eq", r"(?:equals?|equal to|is exactly) (\d+)")]
WIN = r"in the (?:last )?(\d+) minutes(?: before (?:this|the) (?:one|event))?"


def rb_leaf(s, quotes):
    w = re.search(WIN, s)
    n = int(w[1]) if w else None
    rest = re.sub(WIN, "", s)
    def pick(names): return next((k for k in names if k in FEATURES and FEATURES[k].win == n), None)
    table = [
        (r"never paid", None), (r"confirmed", None),
        (r"outgoing payment.*(total|sum)|(total|sum).*outgoing payment", pick([f"f.out_sum_{n}m"])),
        (r"outgoing payment", pick(["f.out_cnt_60m", f"f.out_count_{n}m"])),
        (r"fail\w* to log ?in|failed log ?in|login\w* (that )?failed", pick(["f.dev_fail_30m"] if "device" in s else ["f.failed_25m", f"f.failed_logins_{n}m"])),
        (r"sim\b.*swap", "f.mins_since_sim_swap"), (r"password\b.*reset", "f.mins_since_reset"),
        (r"device change|changed device", "f.mins_since_device_change"),
        (r"card payments?", pick(["f.card_cnt_5m", "f.card_count_10m", "f.card_txn_15m", "f.card_30m"])),
        (r"last active", "event.customer.last_active_days"), (r"account was opened", "event.customer.account_age_days"),
        (r"average monthly|monthly average", "txn.amount_pct_of_monthly_avg" if "percent" in s else "event.customer.avg_monthly_out"),
        (r"still spend", "account.balance"), (r"hour|clock", "txn.hour"),
        (r"beneficiary", "counterparty.mins_since_beneficiary_add"),
        (r"^(?:and |or )?(?:the |its )?(?:transfer )?amount\b", "event.amount"),
    ]
    if "never paid" in s and n is None and not re.search(r"\d|\bnot\b", s):
        return {"fact": "counterparty.is_new", "op": "eq", "value": True}
    for pat, f in table:
        if f and re.search(pat, rest):
            for op, rx in CMP:
                m = re.search(rx, rest)
                if m:
                    return {"fact": f, "op": op, "value": int(next(g for g in m.groups() if g))}
    q = [quotes[int(i)] for i in re.findall(r"\x00(\d+)\x00", s)]
    if q:
        for pat, f in [(r"merchant'?s? category", "event.merchant.category"), (r"merchant'?s? country", "event.merchant.country"),
                       (r"memo", "event.memo"), (r"bill", "event.biller_category")]:
            if re.search(pat, s):
                if "contains any" in s: return {"fact": f, "op": "contains_any", "value": q}
                if "none of" in s: return {"fact": f, "op": "not_in", "value": q}
                if "one of" in s: return {"fact": f, "op": "in", "value": q}
    return None


def rb_group(s, quotes, sep):
    parts, out, buf = [x for x in re.split(sep, s) if x and x.strip(" ,;.")], [], ""
    for p in parts:
        buf = (buf + " " + p).strip()
        l = rb_leaf(buf, quotes)
        if l:
            out.append(l)
            buf = ""
    if re.sub(r"\b(and|on top of (both of )?(those|that|these)|also|then|both|all)\b|[ ,;.:]", "", buf):
        raise CompileError(f"fallback parser cannot read: {buf!r}")
    return out


def rule_based_condition(text):
    quotes = []
    def mask(m):
        quotes.append(m[1])
        return f"\x00{len(quotes) - 1}\x00"
    s = re.sub(r'"([^"]*)"', mask, text).replace("’", "'").lower()
    s = re.sub(r"\([^)]*\)", "", s)
    if re.search(r"includ|count(ing|ed)", s) or "not the case" in s or "missing" in s or "undefined" in s:
        raise CompileError("too complex for the fallback parser")
    m = re.match(r"^(?:if|when|whenever) (.*?),? (?:then )?(?:decline|hold|approve) it\b", s) or \
        re.search(r"\b(?:if|when|whenever) (.*?)(?:\. |\.$|$)", s)
    if not m:
        raise CompileError("no condition found")
    c = m[1].split(": ", 1)[-1] if ": " in m[1] else m[1]
    AND = r",? and |; |, "
    if " either " in " " + c:
        if len(re.findall(r"\beither\b", c)) > 1: raise CompileError("too complex for the fallback parser")
        pre, post = re.split(r"\beither\b", c, maxsplit=1)
        post = re.sub(r" or (more|less)\b", r" or_\1", post)
        alts = [x.replace("or_", "or ") for x in post.split(" or ")]
        kids = []
        for a in alts:
            l = rb_group(a, quotes, AND)
            if len(l) != 1: raise CompileError("too complex for the fallback parser")
            kids += l
        a = rb_group(pre, quotes, AND) + [{"any": kids}]
    else:
        bare = re.sub(r" or (more|less)\b", "", c)
        if " or " in bare or "any one of these:" in m[1]: raise CompileError("too complex for the fallback parser")
        a = rb_group(c, quotes, AND)
    if not a: raise CompileError("no condition found")
    cond = a[0] if len(a) == 1 else {"all": a}
    warn = verify(cond, text)
    if warn: raise CompileError("; ".join(warn))
    return cond


# ------------------------------------------------ entry point
_cache = {}   # text -> future of condition; shared by all nights


async def _batch(texts, futs):
    found = {}
    try:
        if PROVIDERS:
            found = await llm_conditions(texts)
    except Exception:
        log.exception("LLM compile crashed")
    for t in texts:
        try:
            if t not in found:
                found[t] = rule_based_condition(t)
                if PROVIDERS:
                    log.error("used the fallback parser for: %s", t)
                    _cache.pop(t, None)  # let a later night ask the LLM again
            futs[t].set_result(found[t])
        except Exception as x:
            _cache.pop(t, None)
            futs[t].set_exception(x if isinstance(x, CompileError) else CompileError(repr(x)))
            futs[t].exception()


_tasks = set()


async def compile_ruleset(rs):
    live = [r for r in rs["rules"] if r["enabled"]]
    heads = [outcome(r["text"]) for r in live]
    new = list(dict.fromkeys(r["text"] for r in live if r["text"] not in _cache))
    waits = {t: _cache[t] for t in (r["text"] for r in live) if t in _cache}
    if new:
        futs = {t: asyncio.get_running_loop().create_future() for t in new}
        _cache.update(futs)
        waits.update(futs)
        task = asyncio.ensure_future(_batch(new, futs))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    out = []
    for r, o in zip(live, heads):
        when = await asyncio.shield(waits[r["text"]])
        log.info("COMPILED %s: %s => %s", r["id"], r["text"], json.dumps({"when": when, **o}, ensure_ascii=False))
        out.append({"id": r["id"], "priority": r["priority"], "enabled": True, "when": when, **o})
    return out
