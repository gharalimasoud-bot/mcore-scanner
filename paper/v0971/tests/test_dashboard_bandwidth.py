from app import main


def test_dashboard_manifest_tracks_nested_edits_removals_and_order():
    one = {"trade_id": "a", "events": [], "stop_loss": 12, "targets": [15], "current_price": 13}
    two = dict(one, trade_id="b")
    rows = [one, two]
    assert main._dashboard_rows("trades", rows, None) == {"trades": rows}
    initial = main._dashboard_rows("trades", rows, "")
    a, b = initial["versions"]
    assert [r["_version"] for r in initial["trades"]] == [a, b]
    assert "_version" not in one
    known = ",".join(initial["versions"])
    one.update(current_price=14, current_price_timestamp=123, current_price_source="bid",
               unrealized_pnl=2, unrealized_pnl_percent=3)
    assert main._dashboard_rows("trades", [two, one], known) == {"trades": [], "versions": [b, a]}
    for edit in ({"events": [{"event_type": "TP1"}]}, {"stop_loss": 13}, {"targets": [16]},
                 {"remaining_quantity": 1}, {"capacity_released": 1}):
        delta = main._dashboard_rows("trades", [dict(one, **edit), two], known)
        assert delta["versions"][0] != a and delta["versions"][1] == b
        assert [row["trade_id"] for row in delta["trades"]] == ["a"]
    assert main._dashboard_rows("trades", [two], known) == {"trades": [], "versions": [b]}
    assert main._dashboard_rows("trades", [], known) == {"trades": [], "versions": []}


def test_setup_change_and_compact_status(monkeypatch):
    setup = {"ob_id": "s", "symbol": "BTC-SWAP-USDT", "status": "WAITING_1M_RETEST"}
    monkeypatch.setattr(main, "list_v093_setups", lambda: [setup.copy()])
    monkeypatch.setitem(main.ENGINE_RUNTIME, "engine", None)
    full = main.v093_setups()
    assert "versions" not in full and full["count"] == 1
    version, = main.v093_setups("")["versions"]
    assert main.v093_setups(version)["setups"] == []
    setup["retest_confirmed_at_ms"] = 123
    assert len(main.v093_setups(version)["setups"]) == 1
    compact = main.engine_status(compact=True)
    full_status = main.engine_status()
    assert set(compact) == {"websocket_connected", "websocket_stale", "contracts"}
    assert compact == {k: full_status[k] for k in compact}
