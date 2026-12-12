"""Export the Main paper account lifecycle to the existing Excel format."""
from datetime import datetime, timezone
from io import BytesIO
import json

from fastapi import HTTPException, Query
from fastapi.responses import StreamingResponse

from app.core.database import get_db


def history_export(
    start_ms: int | None = Query(default=None, ge=0),
    end_ms: int | None = Query(default=None, ge=0),
):
    """Export complete setup/position lifecycle data for a selected time range."""
    if start_ms is not None and end_ms is not None and end_ms < start_ms:
        raise HTTPException(status_code=400, detail="end_ms must be greater than or equal to start_ms")

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise HTTPException(status_code=500, detail="Excel export dependency is missing") from exc

    def in_range(value):
        if value is None:
            return False
        value = int(value)
        return (start_ms is None or value >= start_ms) and (end_ms is None or value <= end_ms)

    with get_db() as db:
        all_setups = [dict(r) for r in db.execute(
            "SELECT * FROM ob_setups ORDER BY created_at_ms DESC, ob_id DESC"
        ).fetchall()]
        all_setup_events = [dict(r) for r in db.execute(
            "SELECT id,ob_id,event_type,timestamp_ms,details_json FROM v093_setup_events ORDER BY timestamp_ms,id"
        ).fetchall()]
        setup_ids = {r["ob_id"] for r in all_setups if in_range(r["created_at_ms"])}
        setup_ids.update(e["ob_id"] for e in all_setup_events if in_range(e["timestamp_ms"]))
        setup_rows = [r for r in all_setups if r["ob_id"] in setup_ids]

        all_trades = [dict(r) for r in db.execute(
            "SELECT * FROM v093_trades ORDER BY opened_at_ms DESC, trade_id DESC"
        ).fetchall()]
        all_trade_events = [dict(r) for r in db.execute(
            "SELECT id,trade_id,event_type,timestamp_ms,price,pnl,details_json FROM v093_trade_events ORDER BY timestamp_ms,id"
        ).fetchall()]
        tp1_by_trade = {}
        for event in all_trade_events:
            if event["event_type"] == "TP1":
                tp1_by_trade[event["trade_id"]] = event
        trade_ids_in_range = {e["trade_id"] for e in all_trade_events if in_range(e["timestamp_ms"])}
        selected_trades = [t for t in all_trades
            if in_range(t["opened_at_ms"]) or in_range(t["closed_at_ms"]) or t["trade_id"] in trade_ids_in_range]
        trade_ids = {t["trade_id"] for t in selected_trades}
        linked_setup_ids = {t["ob_id"] for t in selected_trades if t.get("ob_id")}
        missing_setup_ids = linked_setup_ids - setup_ids
        if missing_setup_ids:
            setup_rows.extend(r for r in all_setups if r["ob_id"] in missing_setup_ids)
            setup_ids.update(missing_setup_ids)

        setup_events = [e for e in all_setup_events if e["ob_id"] in setup_ids]
        trade_events = [e for e in all_trade_events if e["trade_id"] in trade_ids]
        setup_rows.sort(key=lambda r: (int(r.get("created_at_ms") or 0), str(r.get("ob_id") or "")), reverse=True)
        setup_by_id = {r["ob_id"]: r for r in setup_rows}

    # Keep every selected position's full lifecycle, and attach its source setup
    # even when that setup's creation predates the selected window.
    positions = []
    for trade in selected_trades:
        setup = setup_by_id.get(trade["ob_id"])
        if setup is None:
            with get_db() as db:
                row = db.execute("SELECT * FROM ob_setups WHERE ob_id=?", (trade["ob_id"],)).fetchone()
            setup = dict(row) if row else {}
        try:
            btc_snapshot = json.loads(trade.get("btc_sma_snapshot_json") or "{}")
        except (TypeError, ValueError):
            btc_snapshot = {}
        position = {
            **trade,
            "setup_created_at_ms": setup.get("created_at_ms"),
            "setup_status": setup.get("status"),
            "ob_high": setup.get("ob_high"),
            "ob_low": setup.get("ob_low"),
            "setup_entry": setup.get("entry"),
            "ob_score": setup.get("score"),
            "direction_score": setup.get("direction_score"),
            "five_min_confirmed_at_ms": setup.get("five_min_confirmed_at_ms"),
            "retest_confirmed_at_ms": setup.get("retest_confirmed_at_ms"),
            "entry_activated_at_ms": setup.get("entry_activated_at_ms"),
            "tp1_reached": trade["trade_id"] in tp1_by_trade,
            "tp1_timestamp_ms": (tp1_by_trade.get(trade["trade_id"]) or {}).get("timestamp_ms"),
            "btc_sma_snapshot": json.dumps(btc_snapshot, ensure_ascii=False, separators=(",", ":")),
            "btc_bias_at_entry": btc_snapshot.get("bias"),
            "btc_slot_alignment_at_entry": btc_snapshot.get("alignment"),
            "btc_same_direction_slots_at_entry": btc_snapshot.get("same_direction_slots"),
            "btc_opposite_direction_slots_at_entry": btc_snapshot.get("opposite_direction_slots"),
        }
        for timeframe in ("5m", "15m", "1h"):
            interval = (btc_snapshot.get("intervals") or {}).get(timeframe) or {}
            position[f"btc_sma_{timeframe}_direction"] = interval.get("direction")
            position[f"btc_sma_{timeframe}_close"] = interval.get("close")
            position[f"btc_sma_{timeframe}_value"] = interval.get("sma50")
            position[f"btc_sma_{timeframe}_distance_percent"] = interval.get("distance_percent")
        positions.append(position)

    workbook = Workbook()
    workbook.remove(workbook.active)

    def add_sheet(title, rows):
        ws = workbook.create_sheet(title)
        if not rows:
            ws.append(["No records in selected time range"])
            return
        headers = list(dict.fromkeys(k for row in rows for k in row.keys()))
        ws.append(headers)
        for row in rows:
            ws.append([_excel_value(row.get(h)) for h in headers])
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="243447")
            cell.alignment = Alignment(wrap_text=True)
        for col_idx, header in enumerate(headers, 1):
            sample = [str(ws.cell(r, col_idx).value or "") for r in range(1, min(ws.max_row, 50) + 1)]
            width = min(42, max(12, max((len(v) for v in sample), default=12) + 2))
            ws.column_dimensions[get_column_letter(col_idx)].width = width
        return ws

    def add_raw_sheet(title, rows):
        normalized = []
        for row in rows:
            normalized.append({k: _excel_value(v) for k, v in row.items()})
        return add_sheet(title, normalized)

    # Serialize dict/list values as JSON so every original field is preserved.
    def serialize_rows(rows):
        return [{k: (json.dumps(v, ensure_ascii=False, separators=(",", ":")) if isinstance(v, (dict, list)) else v)
                 for k, v in row.items()} for row in rows]

    add_raw_sheet("Setups", serialize_rows(setup_rows))
    add_raw_sheet("Positions", serialize_rows(positions))
    add_raw_sheet("Setup Events", serialize_rows(setup_events))
    add_raw_sheet("Position Events", serialize_rows(trade_events))
    add_raw_sheet("TP Records", serialize_rows([e for e in trade_events if e["event_type"].startswith("TP") and e["event_type"][2:].isdigit()]))

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"MCORE-v097-history-{stamp}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _excel_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value
