"""Grid of exit policies vs baseline, train/test split by time (first 60% of trades by open time = train)."""
import itertools, json, sys
import backtest as B

tr = B.load()
tr.sort(key=lambda t: t["t0"])
cut = int(len(tr) * 0.6)
TRAIN, TEST = tr[:cut], tr[cut:]

def run(pol, trades):
    rets = [B.simulate(t, pol) for t in trades]
    m = B.metrics(rets)
    # big winners cut short: trades whose 6h peak was >= +100% but policy captured < 50%
    cut_short = 0
    for t, r in zip(trades, rets):
        pk = max(b[2] for b in t["bars"]) / (1 + t["entry_slip"]) - 1
        if pk >= 1.0 and r < 0.5:
            cut_short += 1
    m["big_cut"] = cut_short
    return m

pols = [B.BASELINE]
# fixed-rule variants
for sl, tp in itertools.product([-0.20, -0.25, -0.30], [0.5, 1.0, 1.5, 2.0, None]):
    pols.append(dict(name=f"fixed SL{int(sl*100)} TP{'none' if tp is None else int(tp*100)}", sl=sl, tp=tp))
# trailing (no fixed TP, or TP2x)
for tr_, arm, tp in itertools.product([0.20, 0.25, 0.30, 0.40], [0.10, 0.20, 0.30, 0.50], [None, 2.0]):
    pols.append(dict(name=f"trail{int(tr_*100)} arm{int(arm*100)} TP{'none' if tp is None else int(tp*100)}", sl=-0.25, tp=tp, trail=tr_, trail_arm=arm))
# breakeven
for be in [0.2, 0.3, 0.5]:
    pols.append(dict(name=f"BE@{int(be*100)} TP100", sl=-0.25, tp=1.0, be_at=be))
# ladders + trail
for lad, tr_ in itertools.product([[(0.5, 1/3)], [(1.0, 0.5)], [(0.5, 1/3), (1.0, 0.5)], [(1.0, 0.5), (3.0, 0.5)]], [0.25, 0.35]):
    pols.append(dict(name=f"ladder{[(int(a*100), round(b,2)) for a,b in lad]} trail{int(tr_*100)}", sl=-0.25, tp=None,
                     ladder=lad, be_after_scale=True, trail=tr_, trail_arm=0.3))
# time decay on baseline
for tm, tight in itertools.product([30, 60, 120], [0.08, 0.12]):
    pols.append(dict(name=f"timedecay {tm}m tight{int(tight*100)} TP100", sl=-0.25, tp=1.0, time_min=tm, time_tight=tight))
# rescore-driven policies (entry score = decaying prior only); R is a full rescore config for RS.decide
def R(**kw):
    c = dict(RS.DEFAULTS); c["RESCORE_ENABLED"] = True; c.update(kw); return c
import rescore as RS
for ex, tb, tpp, strong, rtr, spike, add in itertools.product([-999, -55, -40], [-999, -30, -15], [100.0, 150.0],
                                                           [15, 30], [30.0, 40.0], [0.0, 0.5], [0.0, 0.5]):
    pols.append(dict(name=f"RESCORE exit{ex} tight{tb} tp{int(tpp)} strong{strong} runner{int(rtr)} spike{spike} add{add}",
                     sl=-0.25, tp=None, rescore=R(RESCORE_EXIT_BELOW=ex, RESCORE_TIGHTEN_BELOW=tb, RESCORE_TP_PCT=tpp,
                     RESCORE_STRONG_ABOVE=strong, RESCORE_RUNNER_TRAIL_PCT=rtr, RESCORE_SPIKE_SELL_FRAC=spike,
                     RESCORE_ADD_FRAC=add)))
res = []
for p in pols:
    a, b = run(p, TRAIN), run(p, TEST)
    res.append(dict(policy=p, train=a, test=b, all=run(p, tr)))
json.dump(dict(n_train=len(TRAIN), n_test=len(TEST), split_ts=TEST[0]["t0"] if TEST else None,
               results=[{k: (v if k != "policy" else {kk: vv for kk, vv in v.items()}) for k, v in r.items()} for r in res]),
          open("/workspace/exit-research/grid_results.json", "w"), default=str, indent=1)
res.sort(key=lambda r: -r["train"]["total"])
base = res[[i for i, r in enumerate(res) if r["policy"]["name"].startswith("baseline")][0]]
print(f"n={len(tr)} train={len(TRAIN)} test={len(TEST)}")
print("BASE", base["train"], base["test"])
for r in res[:25]:
    print(f"{r['policy']['name'][:70]:<70} TR {r['train']['total']:>8} TE {r['test']['total']:>8} | TE wr {r['test']['win_rate']} avgL {r['test']['avg_loss']} avgW {r['test']['avg_win']} pf {r['test']['pf']} mdd {r['test']['mdd']} cut {r['test']['big_cut']}")
