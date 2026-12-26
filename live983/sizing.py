from decimal import Decimal as D, ROUND_CEILING
from math import lcm
from fractions import Fraction
from parity import partial

CAPS=(15,20,25,30,40,50,100)
def budget(equity):
    if not equity.is_finite() or equity<=0: raise ValueError('equity')
    margin=equity*D('.05')
    return margin,margin*5

def positive(x):
    v=D(str(x))
    if not v.is_finite() or v<=0: raise ValueError('nonpositive spec')
    return v

def grid(a,b):
    # Intersection of the underlying lot step and the contract precision.
    a,b=Fraction(a),Fraction(b)
    den=lcm(a.denominator,b.denominator)
    return D(lcm(int(a*den),int(b*den)))/den

def ceil(q,step):
    return (q/step).to_integral_value(rounding=ROUND_CEILING)*step

class Instrument:
    def __init__(self,c):
        f={x['filterType']:x for x in c['filters']}
        lots=f['LOT_SIZE']
        self.mult=positive(c['contractMultiplier'])
        self.step=grid(positive(lots['stepSize']),positive(c['minTradePrecision'])*self.mult)
        self.tick=positive(f['PRICE_FILTER']['tickSize'])
        self.lo=positive(lots['minQty'])
        self.hi=positive(lots['maxQty'])
        self.minimum=D(f['MIN_NOTIONAL']['minNotional'])
        if self.minimum<0: raise ValueError('invalid minimum')
        self.leverage=positive(c['riskLimits'][0]['maxLeverage'])
        self.market='MARKET_TRADING' in f
        self.status=c['status']

    def smallest(self,p):
        return ceil(max(self.lo,self.minimum/positive(p)),self.step)

    def validate(self,q,p):
        if self.status!='TRADING':return 'HALTED'
        if self.leverage<5:return 'LEVERAGE'
        if p<=0 or p%self.tick:return 'PRICE_GRID'
        if q<self.lo:return 'MIN_QTY'
        if q>self.hi:return 'MAX_QTY'
        if q%self.step:return 'LOT_GRID'
        if q*p<self.minimum:return 'MIN_NOTIONAL'
        return ''

    def size(self,equity,p):
        q=(budget(equity)[1]/positive(p)//self.step)*self.step
        return q,self.validate(q,p)

    def exits(self,q,prices,sign,barriers,stop):
        if not prices:return 'NO_TARGET'
        for i,p in enumerate(prices):
            cut=q*D(str(partial(prices,i,sign,barriers)))
            q-=cut
            for desc,qty,px in [('TP',cut,p),('RESIDUAL',q,stop)]:
                error=self.validate(qty,px)
                if error:return f'{desc}{i+1}_{error}'
        return ''

def report(c,p):
    row={'market':c['symbol'],'price':p}
    try:
        s=Instrument(c)
        row.update(minQty=s.lo,maxQty=s.hi,step=s.step,multiplier=s.mult,tick=s.tick,
                   minNotional=s.minimum,maxLeverageTier1=s.leverage,marketFilter=s.market)
        minimum=s.smallest(p)
        row.update(minCapital=minimum*p*4,min3Half=minimum*p*4*8,min3Worst=minimum*p*4*64)
        for cap in CAPS:
            q,reason=s.size(D(cap),p)
            row[f'entry{cap}']=reason or 'OK'
            row[f'contracts{cap}']=q/s.mult
            for n,label in ((8,'three50'),(64,'three75')):
                row[label+str(cap)]=reason or s.validate(q/n,p) or 'OK'
    except Exception as exc:
        for cap in CAPS:
            row[f'entry{cap}']='SPEC_OR_PRICE_'+str(exc)[:50]
    row['full']='UNVERIFIED: rolling targets, private mode, fees and stop coverage'
    return row
