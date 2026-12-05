import datetime as dt

from safepay.analytics import Analytics, AnalyticsAgent


def _paid(env, customer, sku="single"):
    env.com.risk.now = lambda: dt.datetime.now(dt.UTC).replace(hour=9)
    oid = env.com.create_checkout(customer, [{"sku": sku}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    env.com.events.simulate_paid(env.store.get_order(oid))
    return oid


def _seed(env):
    _paid(env, "anna")
    _paid(env, "anna", "trial")
    _paid(env, "x402:bot", "trial")
    o = env.com.create_checkout("ivan", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(o)                          # unpaid
    return o


def test_templates_compute_exact_numbers(env):
    unpaid = _seed(env)
    a = Analytics(env.com)
    r = a.run("revenue", {"days": 7})
    assert r["gross"] == "1900.00" and r["net"] == "1900.00"
    by_ch = {x["key"]: x for x in a.run("revenue", {"group_by": "channel"})["rows"]}
    assert by_ch["chat"]["gross"] == "1400.00" and by_ch["x402:bot"]["gross"] == "500.00"
    top = a.run("top_products", {"n": 1})["items"][0]
    assert top["sku"] == "trial" and top["qty"] == 2
    u = a.run("unpaid")
    assert u["count"] == 1 and u["items"][0]["order_id"] == unpaid
    funnel = {f["channel"]: f for f in a.run("conversion")["funnel"]}
    assert funnel["all"]["created"] == 4 and funnel["all"]["paid"] == 3
    assert a.run("customers")["repeat"] == 1


def test_params_are_validated_and_unknown_dropped(env):
    a = Analytics(env.com)
    r = a.run("revenue", {"days": "100000", "group_by": "1; DROP TABLE orders", "sql": "SELECT 1"})
    assert r["days"] == 365 and r["group_by"] == "day"
    try:
        a.run("raw_sql", {})
        raise AssertionError("expected the call to raise")
    except ValueError:
        pass


def test_rule_router_without_llm(env):
    _seed(env)
    ag = AnalyticsAgent(Analytics(env.com))
    assert ag.ask("какая выручка за неделю?")["query"] == "revenue"
    assert ag.ask("сколько счетов висят неоплаченными")["query"] == "unpaid"
    assert ag.ask("что продаётся лучше всего за месяц")["params"]["days"] == 30
    assert ag.ask("выручка по каналам агентов")["params"]["group_by"] == "channel"


def test_llm_answer_rejected_if_it_invents_numbers(env):
    _seed(env)

    class LiarLLM:
        def __init__(self):
            self.n = 0

        def json(self, system, user):
            self.n += 1
            if self.n == 1:
                return {"query": "revenue", "params": {"days": 7}}
            return {"answer": "Выручка 987654 ₽ — рекорд!"}

    r = AnalyticsAgent(Analytics(env.com), LiarLLM()).ask("сколько заработали")
    assert r["routed_by"] == "llm" and "1900.00" in r["answer"] and "987654" not in r["answer"]

    class HonestLLM(LiarLLM):
        def json(self, system, user):
            self.n += 1
            return {"query": "revenue", "params": {"days": 7}} if self.n == 1 else \
                {"answer": "За неделю 1900.00 ₽ выручки, возвратов не было."}

    assert AnalyticsAgent(Analytics(env.com), HonestLLM()).ask("выручка?")["answer"].startswith("За неделю 1900.00")
