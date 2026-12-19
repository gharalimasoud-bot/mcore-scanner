"""Read the latest plan separately from the immutable entry and fill records."""
import json


def read_plan(db,trade):
    for (raw,) in db.execute("""SELECT details_json FROM v093_setup_events
            WHERE ob_id=? AND event_type IN ('TRADE_ACTIVATED','HYBRID_TARGETS_UPDATED','DYNAMIC_TARGETS_UPDATED')
            ORDER BY id DESC""",(trade["ob_id"],)):
        data=json.loads(raw)
        if data.get("trade_id")==trade["trade_id"]:
            break
    else:
        data={}
    methods=[item.get("method","STRUCTURAL") for item in data.get("target_details") or []]
    prices=json.loads(trade["targets_json"])
    methods.extend([data.get("target_method") or "LEGACY"]*(len(prices)-len(methods)))
    return dict(target_methods=methods[:len(prices)],target_rejections=data.get("target_rejections",[]),
                target_changes=data.get("changes",[]))
