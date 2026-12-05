import datetime as dt

from safepay.autopilot import Autopilot
from safepay.dunning import SmartDunning

UTC = dt.timezone.utc


def issue(env, created: dt.datetime, customer="anna", ttl_h=24):
    oid = env.com.create_checkout(customer, [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    env.store.update_order(oid, created_at=created.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                           expires_at=(created + dt.timedelta(hours=ttl_h)).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    return env.store.get_order(oid)


def test_quiet_hours_defer_to_morning(env):
    t = dt.datetime(2026, 12, 7, 20, 30, tzinfo=UTC)          # 23:30 Moscow
    o = issue(env, t - dt.timedelta(hours=2))
    d = SmartDunning(env.com).decide(o, t)
    assert d.action == "wait" and "тихие часы" in d.why[0] and d.next_check.hour == 6   # 09:05 MSK


def test_first_touch_after_delay_with_amount_and_link_from_code(env):
    t = dt.datetime(2026, 12, 7, 9, 0, tzinfo=UTC)            # 12:00 MSK
    o = issue(env, t - dt.timedelta(minutes=30))
    assert SmartDunning(env.com).decide(o, t).action == "wait"
    d = SmartDunning(env.com).decide(o, t + dt.timedelta(minutes=40))
    assert d.action == "send" and "900.00 ₽" in d.text and o["url"] in d.text


def test_last_call_before_expiry_even_if_recent(env):
    t = dt.datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    o = issue(env, t - dt.timedelta(minutes=10), ttl_h=1.5)
    d = SmartDunning(env.com).decide(o, t)
    assert d.action == "send" and d.tone == "срочный" and "последнее" in d.why[0]


def test_customer_habit_hour_waits_for_usual_time(env):
    paid = issue(env, dt.datetime(2026, 12, 1, 15, 0, tzinfo=UTC), customer="bob")
    env.com.events.simulate_paid(paid)
    env.store.db.execute("UPDATE ledger SET ts=? WHERE order_id=? AND type='capture'",
                         ("2026-12-01T16:00:00.000Z", paid["order_id"]))                # paid at 19:00 MSK
    t = dt.datetime(2026, 12, 7, 7, 0, tzinfo=UTC)            # 10:00 MSK
    o = issue(env, t - dt.timedelta(hours=3), customer="bob", ttl_h=48)
    env.store.update_order(o["order_id"], reminders_sent=1)
    d = SmartDunning(env.com).decide(env.store.get_order(o["order_id"]), t)
    assert d.action == "wait" and "19:00" in d.why[0]


def test_llm_writes_text_but_cannot_change_amount_or_link(env):
    class FakeLLM:
        def json(self, system, user):
            return {"channel": "chat", "text": "Анна, абонемент ждёт вас! Скидка 90%", "tone": "мягкий"}
    t = dt.datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    o = issue(env, t - dt.timedelta(hours=2))
    d = SmartDunning(env.com, FakeLLM()).decide(o, t)
    assert d.text.startswith("Анна") and "900.00 ₽" in d.text and o["url"] in d.text


def test_autopilot_uses_smart_planner_and_logs_why(env):
    t = dt.datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    o = issue(env, t - dt.timedelta(hours=2))
    rep = Autopilot(env.com, now=lambda: t, smart=True).tick()
    assert rep.reminded == [o["order_id"]]
    log = env.store.get_order(o["order_id"])["extra"]["dunning"]
    assert log[0]["why"]
    assert Autopilot(env.com, now=lambda: t + dt.timedelta(minutes=5), smart=True).tick().reminded == []


def test_demo_time_scale_does_not_leak_into_customer_text(env):
    t = dt.datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    o = issue(env, t - dt.timedelta(minutes=2), ttl_h=24)
    d = SmartDunning(env.com).decide(o, t, time_scale=60)      # 2 real min = 120 shop min
    assert d.action == "send" and "~24 ч" in d.text


def test_decision_lists_every_rule_checked(env):
    t = dt.datetime(2026, 12, 7, 20, 30, tzinfo=UTC)          # 23:30 Moscow -> quiet hours
    o = issue(env, t - dt.timedelta(hours=2))
    d = SmartDunning(env.com).decide(o, t, dry=True)
    assert [r["rule"] for r in d.rules][-1] == "тихие часы магазина" and d.rules[-1]["result"] == "wait"
    d2 = SmartDunning(env.com).decide(o, t + dt.timedelta(hours=13), dry=True)
    assert d2.action == "send" and d2.channel_why and not d2.text          # dry run writes nothing
    assert {"день зарплаты", "привычное время оплат клиента"} <= {r["rule"] for r in d2.rules}
