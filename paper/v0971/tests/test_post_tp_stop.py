import pytest
from app.strategy.ob_hybrid import Trade
from app.trading import native_execution as ex


@pytest.mark.parametrize("side,sign", [("LONG",1),("SHORT",-1)])
@pytest.mark.parametrize("index", [1,2,4])
@pytest.mark.parametrize("gap", [0,.5])
def test_first_live_stop_after_tp(side,sign,index,gap):
    trade=Trade("open","ABC",side,100,20,5)
    trade.target_index=index
    trade.remaining_quantity=.25
    trade.initial_stop=100-sign*4
    trade.stop=100+sign*2
    trade.stop_updates=[dict(timestamp=1000,reason="trailing")]
    assert ex.confirmed_stop_close(None,trade,0,3000) is None
    def tick(p,t):
        book=(p,p+.1,t,t) if sign==1 else (p-.1,p,t,t)
        return ex.execute_quote(trade,book,t)
    assert not tick(trade.stop,1000)
    assert not tick(trade.stop+sign*.1,1001)
    price=trade.stop-sign*gap
    event=tick(price,1002)[0]
    assert event["reason"]=="native_post_tp_live_stop"
    assert event["price"]==price and event["timestamp"]==1002
    assert event["last_target"]==index and "confirmation_15m" not in event
    assert trade.remaining_quantity==0 and not tick(price,1003)
