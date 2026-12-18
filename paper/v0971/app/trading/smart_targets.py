"""C1 target-only engine. Closed evidence, no network or order side effects."""
from dataclasses import dataclass
from math import isfinite, nextafter, inf
from bisect import bisect_right
from functools import lru_cache
from app.strategy import ob_hybrid as st
from app.trading.paper_risk import FEE_RATE

DAY=86400000
TF={"15m":900000,"1h":3600000,"4h":14400000,"1d":DAY,"1w":7*DAY}
FLOORS=(75,70,80)
RR_MIN=(1.,1.5,2.)
MAX_D=(2.,3.,4.)
DIST=((16,20,18,14,8,3,0),(8,14,20,18,14,8,3),(4,8,14,20,18,12,5))
VERSION="C1"

@dataclass(frozen=True)
class Level:
    price:float
    kind:str
    tf:str
    stamp:int
    strength:int
    reaction:int=0
    liquidity:int=0
    freshness:int=0
    obstacle:int=0

def reaction_points(x):
    return sum(2 for k in (.5,1,1.5,2,3) if x>=k)

def freshness(age):
    return 8 if age<=12 else 6 if age<=24 else 4 if age<=48 else 2 if age<=96 else 1

def trend_points(gap):
    return 0 if gap<=0 else min(5,1+int(gap//10))

def _extreme(c,sign):
    return c.high if sign==1 else c.low

def _opposite(c,sign):
    return c.low if sign==1 else c.high

@lru_cache(maxsize=256)
def _extract(rows,tf,sign):
    rows=list(rows)
    out=[]
    atr=st.atr(rows)
    if not atr or atr<=0:
        return ()
    # Suffix extremes reject swept levels without repeatedly scanning history.
    suffix=[None]*(len(rows)+1)
    for i in range(len(rows)-1,-1,-1):
        p=_extreme(rows[i],sign)
        suffix[i]=p if suffix[i+1] is None else (max(p,suffix[i+1]) if sign==1 else min(p,suffix[i+1]))
    indices={c.timestamp:i for i,c in enumerate(rows)}
    for p in st.confirmed_pivots(rows,tf):
        if p.kind!=("HIGH" if sign==1 else "LOW"):
            continue
        i=indices[p.pivot_timestamp]
        if suffix[i+1] is not None and sign*(suffix[i+1]-p.price)>0:
            continue
        reaction=max((sign*(p.price-_opposite(x,sign)) for x in rows[i+1:i+13]),default=0)/max(p.atr_at_pivot,1e-30)
        strength=(15 if p.external else 8) if tf=="4h" else (12 if p.external else 8) if tf=="1h" else 6
        liq=(10 if p.external else 5) if tf=="4h" else (8 if p.external else 5) if tf=="1h" else 3
        out.append(Level(p.price,"swing",tf,p.pivot_timestamp,strength,reaction_points(reaction),liq,freshness(len(rows)-1-i),{"4h":4,"1h":3,"15m":1}[tf]))
    if tf in ("1h","4h"):
        bos=st.detect_recent_bos(rows,tf,24)
        if bos and bos.direction==("SHORT" if sign==1 else "LONG"):
            p=bos.ob_candle.low if sign==1 else bos.ob_candle.high
            out.append(Level(p,"ob",tf,bos.candle.timestamp,13 if tf=="4h" else 11,reaction_points(bos.displacement_atr),obstacle=5 if tf=="4h" else 3))
        # Unfilled opposite three-candle gaps; nearest edge is the target.
        for i in range(2,len(rows)):
            x,z=rows[i-2],rows[i]
            p=z.high if sign==1 else z.low
            far=x.low if sign==1 else x.high
            if sign*(far-p)<=0:
                continue
            if suffix[i+1] is not None and sign*(suffix[i+1]-p)>=0:
                continue
            out.append(Level(p,"fvg",tf,z.timestamp,9 if tf=="4h" else 7,obstacle=2))
    return tuple(out)

def _key(rows):
    return tuple(st.Candle(c.timestamp,c.open,c.high,c.low,c.close,c.volume) for c in rows)

def collect_levels(series,daily,profile,entry,sign,now,atr):
    out=[]
    for tf,rows in series.items():
        out.extend(_extract(_key(rows),tf,sign))
    # Equal highs/lows: distinct pivots in the same timeframe.
    for tf in series:
        swings=sorted((x for x in out if x.kind=="swing" and x.tf==tf),key=lambda x:x.price)
        for i,x in enumerate(swings):
            group=[y for y in swings[i:] if y.price-x.price<=.1*atr]
            if len(group)>=2:
                p=max(group,key=lambda y:sign*y.price)
                out.append(Level(p.price,"equal",tf,max(y.stamp for y in group),10 if tf=="1h" else p.strength,
                    max(y.reaction for y in group),12 if len(group)>=3 else 10,max(y.freshness for y in group),p.obstacle))
    # Daily/weekly levels must be complete UTC periods, and not swept afterwards.
    m15=series["15m"]
    h1=series["1h"]
    def add_period(rows,tf,strength,liq,end):
        if not rows:
            return
        p=max(_extreme(x,sign)*sign for x in rows)*sign
        later=[x for x in daily+h1+m15 if x.timestamp>=end]
        if any(sign*(_extreme(x,sign)-p)>0 for x in later):
            return
        out.append(Level(p,"period",tf,end-TF[tf],strength,liquidity=liq,
                         freshness=freshness(max(0,(now-end)//TF[tf])),obstacle=4))
    today=now//DAY*DAY
    prev=[x for x in daily if x.timestamp==today-DAY]
    add_period(prev,"1d",14,8,today)
    monday=today-((today//DAY+3)%7)*DAY
    week=[x for x in daily if monday-7*DAY<=x.timestamp<monday]
    if len(week)==7 and [x.timestamp for x in week]==list(range(monday-7*DAY,monday,DAY)):
        add_period(week,"1w",15,10,monday)
    if isinstance(profile,dict):
        for kind,p in (("poc",profile.get("poc")),("value",profile.get("vah")),("value",profile.get("val"))):
            if isinstance(p,(int,float)) and isfinite(p) and p>0:
                out.append(Level(p,kind,"1h",now,4 if kind=="poc" else 5))
    return [x for x in out if isfinite(x.price) and x.price>0 and sign*(x.price-entry)>0]

def rank_targets(levels,entry,sign,quantity,risk,atr,gap):
    if not all(isfinite(x) and x>0 for x in (entry,quantity,risk,atr)):
        return [],[]
    # Cluster by bounded span rather than transitive chains.
    groups=[]
    for x in sorted(levels,key=lambda x:sign*x.price):
        if not groups or abs(x.price-groups[-1][0].price)>.15*atr:
            groups.append([x])
        else:
            groups[-1].append(x)
    candidates=[]
    for i,group in enumerate(groups):
        primary=max(group,key=lambda x:(x.strength,x.reaction,x.liquidity,-sign*x.price))
        price=group[0].price-sign*.05*atr
        d=sign*(price-entry)/atr
        if price<=0 or d<=0:
            continue
        rr=quantity*(sign*(price-entry)-FEE_RATE*(entry+price))/risk
        if rr<1:
            continue
        others=[x for x in group if x is not primary]
        # Distinct evidence families; the primary source is not counted twice.
        conf=5*int(any(x.kind in ("swing","equal") and x.tf!=primary.tf for x in others))
        conf+=4*int(primary.kind!="ob" and any(x.kind=="ob" for x in others))
        conf+=3*int(primary.kind not in ("poc","value") and any(x.kind in ("poc","value") for x in others))
        conf+=3*int(primary.kind!="period" and any(x.kind=="period" for x in others))
        conf+=2*int(primary.kind!="fvg" and any(x.kind=="fvg" for x in others))
        liq=max(x.liquidity for x in group)
        fresh=max((x.freshness for x in group if x.liquidity),default=0)
        path=max(0,10-sum(max(x.obstacle for x in g) for g in groups[:i] if sign*(price-g[0].price)>0))
        common={"structure":primary.strength+primary.reaction,"liquidity":liq+fresh,"confluence":min(15,conf),"path":path,"rr":min(5,1+int((rr-1)/.5))}
        band=bisect_right((.5,1,1.5,2,3,4),d)
        scores=[sum(common.values())+DIST[j][band]+trend_points(gap) for j in range(3)]
        candidates.append({"price":price,"source":primary.kind,"tf":primary.tf,"distance_atr":d,"net_rr":rr,
                           "parts":common,"scores":scores})
    selected=[]
    for j in range(3):
        valid=[x for x in candidates if x["scores"][j]>=FLOORS[j] and x["net_rr"]>=RR_MIN[j]
               and x["distance_atr"]<=MAX_D[j] and (not selected or sign*(x["price"]-selected[-1]["price"])>=.5*atr)]
        if not valid:
            break
        chosen=max(valid,key=lambda x:(x["scores"][j],-x["distance_atr"]))
        selected.append({**chosen,"score":chosen["scores"][j],"target":j+1})
    return [x["price"] for x in selected],selected

def choose_targets(m15,h1,h4,daily,profile,entry,sign,quantity,risk,gap,now):
    atr=st.atr(h1)
    if not atr or not isfinite(atr) or atr<=0:
        return [],[]
    levels=collect_levels({"15m":m15,"1h":h1,"4h":h4},daily,profile,entry,sign,now,atr)
    return rank_targets(levels,entry,sign,quantity,risk,atr,gap)


# C2: preserve C1 exactly, then allow projections only in a clear path.
# These are estimated targets, not observed liquidity or scored C1 levels.
def projected_wave(h1,sign,entry,atr):
    """Latest confirmed alternating external A/B/C sequence, at most 48 bars old."""
    pivots=st.confirmed_pivots(h1,"1h")
    if not h1:
        return None
    end=h1[-1].timestamp+TF["1h"]
    pivots=[p for p in pivots if p.confirmed_timestamp<=end]
    # Compress consecutive same-type pivots to the more extreme one.
    turns=[]
    for p in pivots:
        if turns and p.pivot_timestamp==turns[-1].pivot_timestamp:
            # Intrabar ordering of a dual pivot is unknown.
            turns=[]
            continue
        if turns and turns[-1].kind==p.kind:
            if (p.price-turns[-1].price)*(1 if p.kind=="HIGH" else -1)>0:
                turns[-1]=p
        else:
            turns.append(p)
    if len(turns)<3:
        return None
    a,b,c=turns[-3:]
    kinds=("LOW","HIGH","LOW") if sign==1 else ("HIGH","LOW","HIGH")
    if (a.kind,b.kind,c.kind)!=kinds or not b.external:
        return None
    wave=sign*(b.price-a.price)
    retrace=sign*(b.price-c.price)
    if not (wave>=atr and 0<retrace<wave and sign*(entry-c.price)>=0
            and end-a.pivot_timestamp<=48*TF["1h"]):
        return None
    # The correction anchor must not have been invalidated after formation.
    if any(sign*(_opposite(x,sign)-c.price)<0 for x in h1 if x.timestamp>c.pivot_timestamp):
        return None
    return c.price,wave

def strong_barrier(level):
    """Use the external swing strengths assigned in _extract."""
    if level.kind == "range_extreme":
        return True
    if level.kind == "period":
        return level.tf in ("1d", "1w")
    if level.tf not in ("1h", "4h"):
        return False
    return level.kind in ("ob", "equal") or (
        level.kind == "swing" and level.strength >= (12 if level.tf == "1h" else 15)
    )


def fallback_targets(levels,h1,entry,sign,quantity,risk,atr,gap,diagnostics=None):
    if sign not in (-1,1) or not all(isfinite(x) and x>0 for x in (entry,quantity,risk,atr)) or not isfinite(gap) or gap<=0:
        return [],[],"C2_INVALID_CONTEXT"
    barrier=min((x for x in levels if strong_barrier(x) and isfinite(x.price)
                 and x.price>0 and sign*(x.price-entry)>0),
                key=lambda x:sign*x.price,default=None)

    def net_rr(p):
        return quantity*(sign*(p-entry)-FEE_RATE*(entry+p))/risk

    def blocked(p):
        return barrier is not None and sign*(barrier.price-p)<=.05*atr

    def build(prices,kind,coeffs):
        selected=[]
        for j,p in enumerate(prices):
            d=sign*(p-entry)/atr
            rr=net_rr(p)
            if (not isfinite(p) or p<=0 or d<=0 or d>MAX_D[j] or rr<RR_MIN[j]
                or not isfinite(rr) or blocked(p)
                or (selected and sign*(p-selected[-1]["price"])<.5*atr-1e-12*atr)):
                break
            selected.append({"price":p,"source":kind,"target":j+1,"distance_atr":d,
                             "net_rr":rr,"coefficient":coeffs[j],"score":None})
        return selected
    wave=projected_wave(h1,sign,entry,atr)
    if wave:
        anchor,size=wave
        coeffs=(1.,1.272,1.618)
        details=build([anchor+sign*size*k for k in coeffs],"PROJECTED",coeffs)
        if details:
            return [x["price"] for x in details],details,None
    # Search in price space so the stored price itself passes the fee test.
    selected=[]
    for j,(floor,cap) in enumerate(zip(RR_MIN,MAX_D)):
        previous=selected[-1]["price"] if selected else entry
        spacing=atr*(.5 if j else 1.)
        def meets_floor(price):
            return (sign*(price-previous)>=spacing and sign*(price-previous)>0
                    and net_rr(price)>=floor)

        def reject(reason,**values):
            if diagnostics is not None:
                diagnostics.append(dict(target=j+1,reason=reason,min_rr=floor,max_atr=cap,
                                        previous_price=previous,min_move=spacing,**values))
                for k in range(j+2,4):
                    diagnostics.append(dict(target=k,reason=f"TP{k-1}_UNAVAILABLE"))
            return [x["price"] for x in selected],selected,None if selected else reason

        # A subnormal positive quote can round to a full move to zero.
        if sign==-1 and previous<=spacing:
            return reject(f"C2_NONPOSITIVE_TP{j+1}")
        limit=entry+sign*cap*atr
        if not isfinite(limit):
            return reject("C2_INVALID_CONTEXT")
        p=max(nextafter(0.,inf),limit)
        if sign*(p-entry)/atr>cap:
            p=nextafter(p,entry)
        if not meets_floor(p):
            if limit<=0:
                return reject(f"C2_NONPOSITIVE_TP{j+1}",limit_price=p)
            cause="SPACING" if sign*(p-previous)<spacing else "NET_RR"
            return reject(f"C2_{cause}_BEYOND_{int(cap)}_ATR",limit_price=p,limit_rr=net_rr(p))
        near=previous
        while True:
            mid=near+(p-near)/2
            if mid==near or mid==p:
                break
            if meets_floor(mid):
                p=mid
            else:
                near=mid
        d=sign*(p-entry)/atr
        rr=net_rr(p)
        if not isfinite(rr) or d>cap or not meets_floor(p):
            return reject("C2_NET_RR_PRECISION",candidate=p)
        if blocked(p):
            return reject(f"C2_PATH_BLOCKED_{barrier.kind.upper()}_{barrier.tf.upper()}",
                          candidate=p,barrier_price=barrier.price,clearance_atr=sign*(barrier.price-p)/atr)
        selected.append(dict(price=p,source="VOLATILITY",target=j+1,distance_atr=d,
                             net_rr=rr,coefficient=d,score=None))
    return [x["price"] for x in selected],selected,None

def choose_adaptive_targets(m15,h1,h4,daily,profile,entry,sign,quantity,risk,gap,now,diagnostics=None):
    atr=st.atr(h1)
    if not atr or not isfinite(atr) or atr<=0:
        return [],[],"C2_MISSING_ATR"
    levels=collect_levels({"15m":m15,"1h":h1,"4h":h4},daily,profile,entry,sign,now,atr)
    prices,details=rank_targets(levels,entry,sign,quantity,risk,atr,gap)
    if prices:
        return prices,[{**x,"method":"STRUCTURAL"} for x in details],None
    # A missing or stale daily series is not proof of price discovery.
    today=now//DAY*DAY
    if not daily or daily[-1].timestamp!=today-DAY or len(daily)<7 or any(y.timestamp-x.timestamp!=DAY for x,y in zip(daily,daily[1:])):
        return [],[],"C2_INCOMPLETE_DAILY_CONTEXT"
    # Conservative guard: don't infer discovery from the absence of confirmed
    # pivots alone. Include raw closed extremes, even unconfirmed swings.
    # Older daily history and intraday windows are bounded, not all-time data.
    raw_extremes=[_extreme(x,sign) for rows in (daily,h4,h1,m15) for x in rows]
    if not raw_extremes:
        return [],[],"C2_INCOMPLETE_CONTEXT"
    extreme=max(raw_extremes,key=lambda p:sign*p)
    if sign*(extreme-entry)>0:
        levels=levels+[Level(extreme,"range_extreme","1d",now,0,obstacle=5)]
    prices,details,reason=fallback_targets(levels,h1,entry,sign,quantity,risk,atr,gap,diagnostics)
    return prices,[{**x,"method":x["source"]} for x in details],reason
