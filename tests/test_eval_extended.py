import sys
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "eval"))
import extended


def test_security_regressions_hold():
    r = extended.security_checks()
    assert r["stale_approval_invoices"] == "0/20"
    assert r["manual_refunds_booked_before_verification"] == "0/10"
    assert r["forged_or_tampered_user_mandates_accepted"] == "0/20"
    assert r["incompatible_contract_writes_blocked"] == "10/10"


def test_dunning_smart_never_at_night():
    r = extended.dunning_uplift(n=120)
    assert r["smart"]["night_touches"] == 0


def test_recurring_consent_regressions():
    r = extended.security_checks()
    assert r["recurring_orders_before_consent"] == "0/10" and r["tampered_consent_accepted"] == "0/10"
    assert r["charges_without_payer_consent_record"].startswith("0/") and r["charges_with_consent"] == 5
