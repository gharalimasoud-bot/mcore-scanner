"""Read-only indicator overlay, using the existing Direction scoring functions."""
import math
from functools import lru_cache
from app.market.candle_repository import load_closed_candles
from app.market.candles import INTERVAL_MS
from app.strategy.indicators import calculate_indicators, sma
from app.strategy.market_structure import analyze_market_structure
from app.strategy.liquidity import analyze_liquidity
from app.strategy.frvp import calculate_frvp
from app.strategy.daily_levels import calculate_previous_day_levels
from app.strategy.premium_discount import analyze_premium_discount
from app.strategy.elliott_wave import analyze_elliott_waves
from app.signals.evaluation_repository import get_evaluation_for_source
from app.strategy.native_mode import NATIVE


def load_series(symbol, tf, end):
    d=INTERVAL_MS[tf]
    expected=end//d*d-d
    tail=[]
    for c in reversed(load_closed_candles(symbol,tf,end,limit=200)):
        if c.timestamp!=expected: break
        tail.append(c)
        expected-=d
    return list(reversed(tail))


def points(rows,values,tf):
    return [{"time":(c.timestamp+INTERVAL_MS[tf])//1000,"value":float(v)}
            for c,v in zip(rows,values) if math.isfinite(v)]


def build_overlays(symbol,end):
    result={"as_of":end,"sma":{},"rsi":{},"structure":{},"elliott":{},
            "liquidity":None,"profile":None,"daily":None,"premium":None,"scores":None,
            "missing":[]}
    series={tf:load_series(symbol,tf,end) for tf in ("15m","1h","4h","1d")}
    for tf,rows in series.items():
        if len(rows)<50: result["missing"].append(tf)
    for tf in ("1h","4h","1d"):
        rows=series[tf]
        if len(rows)<50: continue
        result["sma"][tf]=points(rows,sma([c.close for c in rows],50),tf)
    for tf in ("1h","4h"):
        rows=series[tf]
        if len(rows)<50: continue
        h=[c.high for c in rows];l=[c.low for c in rows];c=[c.close for c in rows]
        ind=calculate_indicators(rows)
        div=[]
        for side in ("bullish","bearish"):
            d=ind["divergences"]
            if not (d["regular_"+side] or d["hidden_"+side]):continue
            a,b=d[side+"_pivots"]
            div.append({"side":side,"kind":"regular" if d["regular_"+side] else "hidden",
                "points":[{"time":rows[i].timestamp//1000,"value":float((l if side=="bullish" else h)[i]),"rsi":float(ind["rsi"][i])} for i in (a,b)],
                "confirmed":(rows[d[side+"_confirmed_at"]].timestamp+INTERVAL_MS[tf])//1000})
        result["rsi"][tf]={"points":points(rows,ind["rsi"],tf),"divergences":div}
        st=analyze_market_structure(h,l,c)
        result["structure"][tf]={"trend":st["trend"],"events":[
            {"type":e["type"],"direction":e["direction"],"from":rows[e["pivot_index"]].timestamp//1000,
             "to":rows[e["index"]].timestamp//1000,"price":e["level"]}
            for e in st["events"] if "pivot_index" in e][-30:]}
        ew=analyze_elliott_waves(rows,tf)
        candidate=ew.get("candidate")
        result["elliott"][tf]={"status":ew["status"],"qualified":ew.get("qualified_for_signal_score",False),
            "confidence":ew["confidence_score"],"direction":ew["direction"],
            "points":[{"time":rows[w["pivot_index"]].timestamp//1000,"value":w["price"],"label":str(i)}
                      for i,w in enumerate(candidate["waves"])] if candidate else []}
    rows=series["1h"]
    if len(rows)>=50:
        h=[c.high for c in rows];l=[c.low for c in rows];c=[c.close for c in rows]
        liq=analyze_liquidity(h,l,c)
        result["liquidity"]={"levels":[{"price":x["price"],"side":x["side"],"touches":len(x["touches"])}
            for x in liq["buy_side_liquidity"]+liq["sell_side_liquidity"] if not x["swept"]],
            "sweeps":[{"time":rows[e["index"]].timestamp//1000,"price":e["level"],"direction":e["direction"],"type":e["type"]} for e in liq["sweeps"]][-30:]}
        try: result["profile"]=calculate_frvp(rows)
        except ValueError: pass
        pd=analyze_premium_discount(h,l,c)
        if pd["status"]=="VALID":
            pd["from"]=min(rows[pd["swing_high_index"]].timestamp,rows[pd["swing_low_index"]].timestamp)//1000
            result["premium"]=pd
    if len(series["1d"])>=2: result["daily"]=calculate_previous_day_levels(series["1d"])
    if NATIVE and not result["missing"]:
        e=get_evaluation_for_source(symbol,end-INTERVAL_MS["1h"])
        if e:
            result["scores"]={"long":e["long_score"],"short":e["short_score"],
                "coverage":e["coverage_percent"],"long_breakdown":e["long_breakdown"],"short_breakdown":e["short_breakdown"]}
    return result


@lru_cache(maxsize=32)
def cached_overlays(symbol,end):
    result=build_overlays(symbol,end)
    # Caller may bypass cache for incomplete datasets.
    return result
