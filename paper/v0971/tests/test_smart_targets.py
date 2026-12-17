import pytest
from app.trading.smart_targets import Level,rank_targets,trend_points,reaction_points,collect_levels
from app.strategy.ob_hybrid import Candle

def test_threshold_boundaries():
    assert [trend_points(x) for x in (0,1,10,20,30,40)]==[0,1,2,3,4,5]
    assert [reaction_points(x) for x in (0,.5,1,1.5,2,3)]==[0,2,4,6,8,10]

@pytest.mark.parametrize("sign",[1,-1])
def test_rank_order_and_gates(sign):
    levels=[]
    for d in (1,1.8,2.7):
        p=100+sign*d*5
        levels.extend([Level(p,"swing","4h",1,15,10,12,8),Level(p,"ob","1h",1,11),
                       Level(p,"period","1d",1,14),Level(p,"value","1h",1,5),Level(p,"swing","1h",1,12)])
    targets,details=rank_targets(levels,100,sign,2.5,5,5,40)
    assert len(targets)>=1
    assert all(0<x["score"]<=100 for x in details)
    assert all(sign*(b-a)>=2.5 for a,b in zip(targets,targets[1:]))
    assert all(x["net_rr"]>=m for x,m in zip(details,(1,1.5,2)))

def test_no_fabricated_targets():
    assert rank_targets([],100,1,2.5,5,5,40)==([],[])
    assert rank_targets([Level(100.1,"swing","1h",1,12)],100,1,2.5,5,5,40)==([],[])

def test_far_target_rejected():
    assert rank_targets([Level(130,"swing","4h",1,15,10,12,8)],100,1,2.5,5,5,40)==([],[])
