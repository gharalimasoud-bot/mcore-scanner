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
