import datetime as dt

from safepay.briefing import Briefing
from safepay.disputes import DisputeDesk
from tests.test_agent import make_kit

UTC = dt.timezone.utc


def _paid(env, customer="anna", sku="single"):
    env.com.risk.now = lambda: dt.datetime.now(UTC).replace(hour=9)
    oid = env.com.create_checkout(customer, [{"sku": sku}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    env.com.events.simulate_paid(env.store.get_order(oid))
    return oid


def test_briefing_has_money_and_decisions(env):
    kit = make_kit(env, [])
    oid = _paid(env)
    unpaid = env.com.create_checkout("ivan", [{"sku": "pass8"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(unpaid)
    kit.refunds.gateway.propose("refund", oid, "900.00", "заболела")
    kit.disputes.open(oid, "fraud", source="bank")
    b = Briefing(kit).build(use_llm=False)
    f = b["facts"]
    assert f["yesterday"]["gross"] == "900.00" and f["unpaid"]["count"] == 1
    assert len(f["decisions"]["approvals"]) == 1 and f["decisions"]["disputes"]
    assert "900.00" in b["text"] and "заявок ждут решения" in b["text"] and "диспуты" in b["text"]


def test_sent_once_per_day_after_hour(env):
    kit = make_kit(env, [])
    early = Briefing(kit, now=lambda: dt.datetime(2026, 12, 7, 4, 0, tzinfo=UTC))   # 07:00 MSK
    assert early.maybe_send() is None
    late = Briefing(kit, now=lambda: dt.datetime(2026, 12, 7, 7, 0, tzinfo=UTC))    # 10:00 MSK
    assert late.maybe_send() and late.maybe_send() is None
    assert any("Сводка" in m["text"] for m in env.store.outbox("owner"))


def test_llm_text_rejected_if_numbers_invented(env):
    class Liar:
        def json(self, s, u):
            return {"text": "Вчера заработали 777777 ₽"}
    kit = make_kit(env, [])
    kit.llm = Liar()
    b = Briefing(kit).build()
    assert b["by"] == "template" and "777777" not in b["text"]
