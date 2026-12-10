"""Run:  export GROQ_API_KEY='...'; python check_llm.py
Compiles practice rules and compares with known answers. Shows the time for each."""
import asyncio, json, time
import compiler as C
A = lambda *x: {"all": list(x)}
O = lambda *x: {"any": list(x)}
L = lambda f, o, v: {"fact": f, "op": o, "value": v}
T = " Hold it for the analysts as mule activity, and keep checking the rest."
CASES = [
 ("If 3 or more different accounts, counting this transfer too, have sent money to the same payee account in the 60 minutes before this one." , L("f.senders_to_cp_60m","gte",3)),
 ("When the number of different accounts that earlier sent transfers to this payee account in the 60 minutes before this one, not counting this one, is more than 4.", L("f.payers_60m","gt",4)),
 ("If the total of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, including this one, is at least 90000 Taka.", L("f.out_sum_30m_inc","gte",90000)),
 ("If whether the payee is new equals the number 1.", L("counterparty.is_new","eq",1)),
 ("If both the customer is elderly and it is not the case that either the transfer was sent by RTGS or the memo contains any of these, ignoring case: \"বিনিয়োগ\", \"Prize\".", A(L("event.customer.segment","eq","ELDERLY"),{"not":O(L("event.rail","eq","RTGS"),L("event.memo","contains_any",["বিনিয়োগ","Prize"]))})),
 ("If the merchant's country is none of these: \"BD\", and the same card made 3 or more card payments of 100 Taka or less in the 10 minutes before this one.", A(L("event.merchant.country","not_in",["BD"]),L("f.small_card_10m","gte",3))),
 ("If the customer's fraud risk score is more than 70.", "UNDEFINED"),
 ("If the customer failed to log in 2 or more times in the 35 minutes before this event.", "UNDEFINED"),
 ("If the customer's last password reset method is missing or null, and the account's balance that could still be spent just before this is less than 500 Taka.", A({"fact":"f.last_reset_method","op":"is_missing"},L("account.balance","lt",500))),
]
N0 = [r for d in json.load(open("Night_Watch_Night_0.json"))["deliveries"] for r in (d["event"].get("rules") or d["event"].get("config", {}).get("rules") or {}).get("rules", [])]
ATO2 = A(L("f.mins_since_sim_swap","lte",60), L("counterparty.is_new","eq",True), O(L("event.amount","gte",50000), L("f.out_count_10m","gte",1)))
ATO3 = A(L("f.failed_logins_45m","gte",2), L("f.mins_since_sim_swap","lte",60))
CASES = [(r["text"], ATO2 if r["id"] == "R-ATO-02" else ATO3) for r in N0] + [(q + T, w) for q, w in CASES]
def canon(c):
    if not isinstance(c, dict): return c
    if "fact" in c: return (c["fact"], c["op"], None if c["op"] == "is_missing" else json.dumps(c.get("value"), ensure_ascii=False))
    k = next(iter(c)); return (k, canon(c[k]) if k == "not" else sorted(map(str, map(canon, c[k]))))
async def main():
    if not C.PROVIDERS: return print("GROQ_API_KEY is not set")
    print("models:", ", ".join(p["model"] for p in C.PROVIDERS))
    good = 0
    for i in range(0, len(CASES), 3):
        part = CASES[i:i + 3]; t = time.time()
        res = await C.llm_conditions([q for q, _ in part])
        print(f"--- {time.time() - t:.1f}s")
        for q, want in part:
            got = res.get(q)
            ok = got is not None and (str(got.get("fact", "")).startswith("undefined.") if want == "UNDEFINED" else canon(got) == canon(want))
            good += ok
            print("OK  " if ok else "DIFF", q[:90])
            if not ok: print("   got ", json.dumps(got, ensure_ascii=False), "\n   want", want)
    print(f"{good}/{len(CASES)}")
asyncio.run(main())
