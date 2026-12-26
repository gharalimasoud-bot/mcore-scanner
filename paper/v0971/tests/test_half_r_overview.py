from app.main import _half_r_exit


def test_protected_losses_only():
    stop = dict(event_type="STOP_LOSS")
    row = dict(status="STOPPED OUT", target_index=0, realized_pnl=-.12,
               events=[stop], stop_updates=[dict(reason="native_half_r_fee_adjusted_entry")])
    assert _half_r_exit(row)
    for change in (dict(status="ACTIVE"), dict(realized_pnl=0), dict(target_index=1),
                   dict(events=[dict(event_type="TP1"),stop]), dict(stop_updates=[]),
                   dict(events=[dict(event_type="HARD_LOSS_25_PERCENT_MARGIN")]),
                   dict(stop_updates=[dict(reason="native_structural_initial_stop")])):
        assert not _half_r_exit(row | change)


def test_native_win_rate_excludes_protected_but_keeps_net_pnl():
    from app.main import _native_closed_results
    closed = [dict(trade_id=i, realized_pnl=p) for i, p in enumerate([2, 1, 3, -1, -.25])]
    assert _native_closed_results(closed, {4: -.25}) == (3, 1, 4)
    assert _native_closed_results(closed[-1:], {4: -.25}) == (0, 0, 0)
    assert sum(t["realized_pnl"] for t in closed) == 4.75


def test_live_ob_protection_is_separate_from_win_rate():
    assert _half_r_exit(dict(status="STOPPED OUT", target_index=0, realized_pnl=-.6,
                             events=[dict(event_type="STOP_LOSS")],
                             stop_updates=[dict(reason="native_half_r_live_ob")]))


def test_profit_lock_only_counts_pre_tp1_stop_fills():
    from app.main import _profit_lock_exit
    from app.trading.native_execution import LOCK_REASON
    stop = dict(event_type="STOP_LOSS", details=dict(reason=LOCK_REASON))
    row = dict(status="STOPPED OUT", target_index=0, realized_pnl=2.15,
               events=[stop], stop_updates=[dict(reason=LOCK_REASON)])
    assert _profit_lock_exit(row) and not _half_r_exit(row)
    assert _profit_lock_exit(row | dict(realized_pnl=-.03))
    assert _profit_lock_exit(row | dict(events=[dict(event_type="STOP_LOSS",
        details=dict(reason=LOCK_REASON, estimated=True))]))
    for change in (dict(status="ACTIVE"), dict(target_index=1), dict(events=[]),
                   dict(events=[dict(event_type="TP1"),stop]),
                   dict(events=[dict(event_type="HARD_LOSS_25_PERCENT_MARGIN")]),
                   dict(events=[dict(event_type="STOP_LOSS",details=dict(reason="native_half_r_live_ob"))])):
        assert not _profit_lock_exit(row | change)
