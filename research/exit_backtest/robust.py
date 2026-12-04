"""Neighborhood, component ablation and split robustness for the chosen rescore setup."""
import json, sys, itertools
import backtest as B
sys.path.insert(0, "/workspace/grog-repo"); import rescore as RS
tr = sorted(B.load(), key=lambda t: t["t0"])
def R(**kw):
    c = dict(RS.DEFAULTS); c["RESCORE_ENABLED"] = True; c.update(kw); return c
BIG = 1.0
def run(pol, ts):
    rets, cut = [], 0
    for t in ts:
        r = B.simulate(t, pol); rets.append(r)
        pk = max(b[2] for b in t["bars"]) / (1 + t["entry_slip"]) - 1
        if pk >= BIG and r < 0.5: cut += 1
    m = B.metrics(rets); m["big_cut"] = cut; return m
CORE = dict(RESCORE_EXIT_BELOW=-40, RESCORE_TIGHTEN_BELOW=-25, RESCORE_TP_PCT=100.0, RESCORE_STRONG_ABOVE=30,
            RESCORE_EXIT_IF_PNL_BELOW_PCT=10.0, RESCORE_RUNNER_TRAIL_PCT=35.0, RESCORE_RUNNER_LOCK_PCT=50.0,
            RESCORE_SPIKE_SELL_FRAC=0.0, RESCORE_ADD_FRAC=0.0, RESCORE_ADD_ABOVE=15)
def P(name, **kw):
    return dict(name=name, sl=-0.25, tp=None, rescore=R(**dict(CORE, **kw)))
n = len(tr); cut = int(n * 0.6); TRAIN, TEST = tr[:cut], tr[cut:]
out = {"n": n, "train": len(TRAIN), "test": len(TEST)}
fixed = [B.BASELINE, dict(name="fixed SL-20 TP100", sl=-0.20, tp=1.0), dict(name="BE@20 TP100", sl=-0.25, tp=1.0, be_at=0.20),
         dict(name="trail30 arm10 TP200", sl=-0.25, tp=2.0, trail=0.30, trail_arm=0.10),
         dict(name="ladder 50%@+100 trail35", sl=-0.25, tp=None, ladder=[(1.0, 0.5)], trail=0.35, trail_arm=1.0, be_after_scale=True)]
cands = [P("RESCORE recommended")]
abl = [P("rescore: exit only (no tighten, no runner)", RESCORE_TIGHTEN_BELOW=-999, RESCORE_STRONG_ABOVE=999),
       P("rescore: tighten only (no score exit, no runner)", RESCORE_EXIT_BELOW=-999, RESCORE_STRONG_ABOVE=999),
       P("rescore: runner only (TP decision)", RESCORE_EXIT_BELOW=-999, RESCORE_TIGHTEN_BELOW=-999),
       P("rescore recommended + spike sale 50%", RESCORE_SPIKE_SELL_FRAC=0.5),
       P("rescore recommended + pyramid 50% (add>=15)", RESCORE_ADD_FRAC=0.5),
       P("rescore recommended, runner trail 25%", RESCORE_RUNNER_TRAIL_PCT=25.0),
       P("rescore recommended, TP decision at +150%", RESCORE_TP_PCT=150.0),
       P("rescore recommended, entry stop -20%", RESCORE_INITIAL_STOP_PCT=-20)]
rows = []
for p in fixed + cands + abl:
    rows.append(dict(name=p["name"], train=run(p, TRAIN), test=run(p, TEST), all=run(p, tr)))
out["table"] = rows
nb = []
for ex, tb, st in itertools.product([-30, -35, -40, -45, -50, -55], [-999, -35, -30, -25, -20], [15, 20, 30, 40]):
    p = P("", RESCORE_EXIT_BELOW=ex, RESCORE_TIGHTEN_BELOW=tb, RESCORE_STRONG_ABOVE=st)
    nb.append(dict(exit=ex, tight=tb, strong=st, train=run(p, TRAIN)["total"], test=run(p, TEST)["total"]))
out["neighborhood"] = nb
pnl_gate = []
for g in [-15, -10, -5, 0, 10]:
    p = P("", RESCORE_EXIT_IF_PNL_BELOW_PCT=g)
    pnl_gate.append(dict(gate=g, train=run(p, TRAIN)["total"], test=run(p, TEST)["total"]))
out["pnl_gate"] = pnl_gate
splits = []
for frac in [0.4, 0.5, 0.6, 0.7]:
    k = int(n * frac); a, b = tr[:k], tr[k:]
    splits.append(dict(split=frac, base_tr=run(B.BASELINE, a)["total"], base_te=run(B.BASELINE, b)["total"],
                       rs_tr=run(cands[0], a)["total"], rs_te=run(cands[0], b)["total"]))
folds = []
for j in range(4):
    part = tr[j * n // 4:(j + 1) * n // 4]
    folds.append(dict(fold=j + 1, n=len(part), base=run(B.BASELINE, part)["total"], rescore=run(cands[0], part)["total"]))
out["splits"] = splits; out["folds"] = folds
json.dump(out, open("/workspace/exit-research/robust.json", "w"), indent=1)
for r in rows:
    print(f"{r['name'][:52]:<52} TR {r['train']['total']:>8} TE {r['test']['total']:>8} ALL {r['all']['total']:>8} | all wr {r['all']['win_rate']} W {r['all']['avg_win']} L {r['all']['avg_loss']} pf {r['all']['pf']} mdd {r['all']['mdd']} cut {r['all']['big_cut']}")
print("neighborhood: test>0 share", sum(1 for x in nb if x["test"] > 0), "/", len(nb), " train>base", sum(1 for x in nb if x["train"] > -49.35))
for ex in [-30, -35, -40, -45, -50, -55]:
    print(ex, [(x["tight"], x["strong"], x["train"], x["test"]) for x in nb if x["exit"] == ex and x["strong"] == 30])
print("pnl gate", pnl_gate); print("splits", splits); print("folds", folds)
