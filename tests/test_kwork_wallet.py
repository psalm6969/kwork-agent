from datetime import date, timedelta

import pytest

from agency.platform import Project, Proposal
from agency.release import permits_kwork
from agency.store import Store


def date_ahead(days=30):
    return (date.today() + timedelta(days=days)).isoformat()


def draft(store, key):
    store.upsert(Project("kwork", key, "", "Excel", budget_max=900))
    store.offer("kwork", Proposal(key, "Draft", "Body", 750, 2))


def test_reservation_and_debit_survive_restart_once(tmp_path):
    path = tmp_path / "db"
    store = Store(path)
    store.confirm_kwork_connects(2, date_ahead(), source="fixture")
    store.update(mode="full_auto", mvp_verified=True)
    for key in ("23", "24"):
        draft(store, key)
    store.before_click("kwork", "23", lambda: False)
    assert (store.kwork_connects()["remaining"], store.kwork_connects()["reserved"],
            store.kwork_connects_available()) == (2, 1, 1)
    store = Store(path)
    store.recover()
    with pytest.raises(PermissionError, match="сверить"):
        store.before_click("kwork", "24", lambda: False)
    with pytest.raises(ValueError, match="сверка"):
        store.confirm_kwork_connects(1, date_ahead(), source="fixture")
    store.finish_offer("kwork", "23", "sent", "receipt")
    store.finish_offer("kwork", "23", "sent", "same receipt")
    assert (store.kwork_connects()["remaining"], store.kwork_connects()["reserved"]) == (1, 0)
    store.before_click("kwork", "24", lambda: False)
    store.finish_offer("kwork", "24", "unknown", "transport disconnected")
    assert store.reconcile_owner_no_debit("24")
    assert store.kwork_connects_available() == 1
    with pytest.raises(PermissionError):
        store.before_click("kwork", "24", lambda: False)


def test_zero_and_renewal_hold_sales_only(tmp_path):
    store = Store(tmp_path / "db")
    store.update(mode="full_auto", mvp_verified=True)
    draft(store, "25")
    store.confirm_kwork_connects(0, date_ahead(), source="fixture")
    with pytest.raises(PermissionError, match="коннекты"):
        store.before_click("kwork", "25", lambda: False)
    assert store.settings()["mode"] == "full_auto" and not store.settings()["paused"]
    store.confirm_kwork_connects(13, date_ahead(), source="fixture")
    store.write("UPDATE kwork_wallet SET renew_on=?", (date_ahead(-1),))
    assert store.kwork_connects()["needs_check"] and store.kwork_connects_available() == 0
    store.confirm_kwork_connects(13, date_ahead(), source="fixture")
    assert store.kwork_connects_available() == 13


def test_browser_read_policy_uses_stop_and_mode_without_documentary_grant(tmp_path):
    store = Store(tmp_path / "db")
    marker = tmp_path / "stop.flag"
    permit = permits_kwork(store, marker, modes={"dry_run", "full_auto"}, writes=True)
    assert permit("scan") and permit("scan_paginated") and permit("read_order")
    assert not permit("submit")
    store.update(mode="full_auto", mvp_verified=True)
    assert permit("submit")
    marker.touch()
    assert not permit("scan") and not permit("submit")
