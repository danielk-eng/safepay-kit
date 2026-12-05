import datetime as dt
from decimal import Decimal
from pathlib import Path

from safepay import ab
from safepay.autopilot import Autopilot
from safepay.commerce import Commerce
from safepay.config import load_config
from safepay.fake_mcp import FakeYooKassaMCP
from safepay.mandates import MandateSigner, new_open_mandate
from safepay.store import Store

ROOT = Path(__file__).resolve().parents[1]


def test_assignment_deterministic_and_balanced():
    arms = [ab.arm_for(f"SP-{i:06X}", "exp-1") for i in range(4000)]
    share = arms.count("fixed") / len(arms)
    assert 0.47 < share < 0.53
    assert arms == [ab.arm_for(f"SP-{i:06X}", "exp-1") for i in range(4000)]
    assert arms != [ab.arm_for(f"SP-{i:06X}", "exp-2") for i in range(4000)]


def test_intervals_and_verdicts():
    lo, hi = ab.wilson(80, 100)
    assert 0.70 < lo < 0.8 < hi < 0.88
    dlo, dhi = ab.newcombe(80, 100, 60, 100)
    assert 0 < dlo < 0.2 < dhi
    assert 300 < ab.n_needed(0.6) < 450


def _school():
    cfg = load_config(ROOT / "tests" / "fixtures" / "merchants" / "online_school.yaml")
    store, signer = Store(), MandateSigner("t")
    com = Commerce(cfg, FakeYooKassaMCP(), store, signer)
    m = new_open_mandate(signer, cfg.merchant_id, budget=Decimal("10000000"), max_per_order=Decimal("100000"))
    store.save_mandate(m)
    return cfg, com, store, m


def test_autopilot_assigns_sticky_arm_and_report_is_intent_to_treat():
    cfg, com, store, m = _school()
    sku = cfg.catalog[0].sku
    ids = []
    for i in range(12):
        oid = com.create_checkout(f"c{i}", [{"sku": sku}], mandate_id=m["id"]).data["order"]["order_id"]
        com.complete_checkout(oid)
        ids.append(oid)
    for o in ids[:3]:                      # paid before the autopilot ever saw them
        com.events.simulate_paid(store.get_order(o))
    Autopilot(com, time_scale=1).tick()
    got = {o: (store.get_order(o).get("extra") or {}).get("ab", {}).get("arm") for o in ids[3:]}
    assert all(got[o] == ab.arm_for(o, "smart-vs-fixed-1", 0.5) for o in ids[3:])
    Autopilot(com, time_scale=1).tick()
    assert {o: store.get_order(o)["extra"]["ab"]["arm"] for o in ids[3:]} == got   # sticky
    for o in ids[3:6]:
        com.events.simulate_paid(store.get_order(o))
    r = ab.report(store, cfg)
    assert r["enabled"] and "мало данных" in r["verdict"]
    assert r["arms"]["smart"]["invoices"] + r["arms"]["fixed"]["invoices"] == 6     # incl. 3 early payers


def test_fixed_arm_follows_schedule_not_smart_planner():
    cfg, com, store, m = _school()
    sku = cfg.catalog[0].sku
    fixed = None
    for i in range(40):
        oid = com.create_checkout(f"f{i}", [{"sku": sku}], mandate_id=m["id"]).data["order"]["order_id"]
        if ab.arm_for(oid, "smart-vs-fixed-1") == "fixed":
            com.complete_checkout(oid)
            fixed = oid
            break
    assert fixed
    first = cfg.reminder_after_minutes[0]
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=first + 1)
    rep = Autopilot(com, now=lambda: later, time_scale=1).tick()
    assert fixed in rep.reminded
    assert not (store.get_order(fixed).get("extra") or {}).get("dunning")   # no smart-planner record
