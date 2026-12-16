"""v0.980 timeframe adapter; retain the v0.971 Direction weights."""
from app.signals.scoring import score_evaluation
from app.signals.evidence_adapter import (adapt_liquidity, adapt_rsi_divergence,
    adapt_daily_levels, adapt_frvp, adapt_elliott)
from app.strategy.indicators import calculate_indicators
from app.strategy.market_structure import analyze_market_structure
from app.strategy.liquidity import analyze_liquidity
from app.strategy.frvp import calculate_frvp
from app.strategy.daily_levels import calculate_previous_day_levels
from app.strategy.elliott_wave import analyze_elliott_waves


def aggregate(items, timeframe):
    items = [x for x in items if x.get("status") != "MISSING"]
    if not items:
        return {"status":"MISSING","long_strength":None,"short_strength":None,
                "timeframe":timeframe,"reason":"No valid evidence"}
    l = sum(x["long_strength"] for x in items)/len(items)
    s = sum(x["short_strength"] for x in items)/len(items)
    return {"status":"NEUTRAL" if l==s==0 else "PASS",
            "long_strength":l,"short_strength":s,"timeframe":timeframe,
            "coverage_fraction":len(items)/2,"interval_breakdown":items}


def evaluate_hourly(rows):
    if any(len(rows.get(tf,())) < 50 for tf in ("15m","1h","4h","1d")):
        raise ValueError("insufficient candle history")
    h1 = rows["1h"]
    highs, lows, closes = ([getattr(c,k) for c in h1] for k in ("high","low","close"))
    directions = {}
    for tf in ("1h","4h","1d"):
        series = rows[tf]
        average = sum(c.close for c in series[-50:])/50
        directions["sma_"+tf] = "BULLISH" if series[-1].close>average else "BEARISH" if series[-1].close<average else "NEUTRAL"
    for tf in ("1h","4h"):
        series=rows[tf]
        directions["structure_"+tf]=analyze_market_structure(
            [c.high for c in series],[c.low for c in series],
            [c.close for c in series])["trend"]
    evidence = {
        "multi_timeframe": {"status":"PASS",
            "long_strength":sum(v=="BULLISH" for v in directions.values())/5,
            "short_strength":sum(v=="BEARISH" for v in directions.values())/5,
            "timeframe":"1h/4h/1d","components":directions},
        "liquidity":adapt_liquidity(analyze_liquidity(highs,lows,closes),"1h",h1[-1].timestamp),
        "rsi_divergence":aggregate([adapt_rsi_divergence(calculate_indicators(rows[t]),t,rows[t][-1].timestamp)
                                   for t in ("1h","4h")],"1h/4h"),
        "volume_profile":adapt_frvp(calculate_frvp(h1),closes[-1],h1[-1].timestamp),
        "daily_levels":adapt_daily_levels(calculate_previous_day_levels(rows["1d"]),closes[-1],rows["1d"][-1].timestamp),
        "elliott_wave":aggregate([adapt_elliott(analyze_elliott_waves(rows[t],t,allow_4h=True),rows[t][-1].timestamp)
                                  for t in ("1h","4h")],"1h/4h"),
    }
    result=score_evaluation(evidence)
    return {"LONG":result["long"]["score"],"SHORT":result["short"]["score"],
            "coverage":result["coverage_percent"],"source":h1[-1].timestamp+3_600_000,
            "breakdown":{"LONG":result["long"]["breakdown"],"SHORT":result["short"]["breakdown"]}}


def btc_slots(rows):
    """Scale v0.971 directional capacity to a hard four-position maximum."""
    directions=[]
    for tf in ("1h","4h","1d"):
        series=rows.get(tf,())
        if len(series)<50:
            return {"LONG":2,"SHORT":2}
        avg=sum(c.close for c in series[-50:])/50
        directions.append(1 if series[-1].close>avg else -1 if series[-1].close<avg else 0)
    if directions==[1,1,1]:
        return {"LONG":3,"SHORT":1}
    if directions==[-1,-1,-1]:
        return {"LONG":1,"SHORT":3}
    return {"LONG":2,"SHORT":2}
