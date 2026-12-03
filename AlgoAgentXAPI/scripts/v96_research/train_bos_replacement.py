from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time

import numpy as np
import pandas as pd
from catboost import CatBoostClassifier
from sklearn.metrics import roc_auc_score, average_precision_score, log_loss, brier_score_loss

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCE = ROOT / "tests" / "fixtures" / "XAUUSD_M5_V9_6_MERGED_STANDALONE.py"
FEATURES = [
    "side", "atr14", "range_atr", "body_atr", "close_pos",
    "upper_wick_atr", "lower_wick_atr", "volume_ratio_12", "volume_ratio_48",
    "ret_3_atr", "ret_8_atr", "ret_24_atr", "ret_48_atr",
    "prior24_break_atr", "prior48_break_atr", "ema20_dist_atr", "ema50_dist_atr",
    "ema20_ema50_gap_atr", "hour_sin", "hour_cos", "weekday", "stop_dist_atr",
]


def load_source(path: Path):
    spec = importlib.util.spec_from_file_location("v96_bos_source", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load V9.6 source: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_features(df: pd.DataFrame, bos: pd.DataFrame) -> tuple[pd.DataFrame, np.ndarray]:
    o, h, l, c, v = (df[k].to_numpy(float) for k in ("Open", "High", "Low", "Close", "Volume"))
    prev = np.r_[np.nan, c[:-1]]
    tr = np.maximum.reduce((h-l, np.abs(h-prev), np.abs(l-prev)))
    atr = pd.Series(tr).ewm(alpha=1/14, adjust=False, min_periods=14).mean().to_numpy(float)
    span = np.maximum(h-l, 1e-9)
    body = np.abs(c-o)
    close_pos = (c-l)/span
    upper = h - np.maximum(o, c)
    lower = np.minimum(o, c) - l
    vol12 = pd.Series(v).shift(1).rolling(12, min_periods=12).mean().to_numpy(float)
    vol48 = pd.Series(v).shift(1).rolling(48, min_periods=48).mean().to_numpy(float)
    hi24 = pd.Series(h).rolling(24, min_periods=24).max().shift(1).to_numpy(float)
    lo24 = pd.Series(l).rolling(24, min_periods=24).min().shift(1).to_numpy(float)
    hi48 = pd.Series(h).rolling(48, min_periods=48).max().shift(1).to_numpy(float)
    lo48 = pd.Series(l).rolling(48, min_periods=48).min().shift(1).to_numpy(float)
    ema20 = pd.Series(c).ewm(span=20, adjust=False).mean().to_numpy(float)
    ema50 = pd.Series(c).ewm(span=50, adjust=False).mean().to_numpy(float)
    ts = pd.DatetimeIndex(pd.to_datetime(df.Date, utc=True))
    hour = ts.hour.to_numpy(float) + ts.minute.to_numpy(float)/60.0
    side = pd.to_numeric(bos.Position, errors="coerce").fillna(0).to_numpy(int)
    rows = np.flatnonzero(side != 0)
    div = np.maximum(atr, 1e-9)
    out = pd.DataFrame({
        "side": side[rows].astype(float),
        "atr14": atr[rows],
        "range_atr": span[rows]/div[rows],
        "body_atr": body[rows]/div[rows],
        "close_pos": close_pos[rows],
        "upper_wick_atr": upper[rows]/div[rows],
        "lower_wick_atr": lower[rows]/div[rows],
        "volume_ratio_12": v[rows]/np.maximum(vol12[rows], 1.0),
        "volume_ratio_48": v[rows]/np.maximum(vol48[rows], 1.0),
        "ret_3_atr": (c[rows]-np.r_[np.full(3, np.nan), c[:-3]][rows])/div[rows],
        "ret_8_atr": (c[rows]-np.r_[np.full(8, np.nan), c[:-8]][rows])/div[rows],
        "ret_24_atr": (c[rows]-np.r_[np.full(24, np.nan), c[:-24]][rows])/div[rows],
        "ret_48_atr": (c[rows]-np.r_[np.full(48, np.nan), c[:-48]][rows])/div[rows],
        "prior24_break_atr": np.where(side[rows]>0,(c[rows]-hi24[rows])/div[rows],(lo24[rows]-c[rows])/div[rows]),
        "prior48_break_atr": np.where(side[rows]>0,(c[rows]-hi48[rows])/div[rows],(lo48[rows]-c[rows])/div[rows]),
        "ema20_dist_atr": (c[rows]-ema20[rows])/div[rows],
        "ema50_dist_atr": (c[rows]-ema50[rows])/div[rows],
        "ema20_ema50_gap_atr": (ema20[rows]-ema50[rows])/div[rows],
        "hour_sin": np.sin(2*np.pi*hour[rows]/24.0),
        "hour_cos": np.cos(2*np.pi*hour[rows]/24.0),
        "weekday": ts.dayofweek.to_numpy(float)[rows],
        "stop_dist_atr": np.abs(c[rows]-pd.to_numeric(bos.strategy_stop_loss,errors="coerce").to_numpy(float)[rows])/div[rows],
    })
    return out.replace([np.inf, -np.inf], np.nan), rows


def label_candidates(df: pd.DataFrame, bos: pd.DataFrame, rows: np.ndarray, *, max_horizon: int = 1000):
    n = len(df)
    o=df.Open.to_numpy(float); h=df.High.to_numpy(float); l=df.Low.to_numpy(float)
    positions=bos.Position.to_numpy(int)
    stops=pd.to_numeric(bos.strategy_stop_loss, errors="coerce").to_numpy(float)
    targets=pd.to_numeric(bos.strategy_target, errors="coerce").to_numpy(float)
    y=[]; exit_reason=[]; realized_r=[]; entry_idx=[]
    for i in rows:
        ent=i+1
        if ent>=n:
            y.append(np.nan); exit_reason.append("NO_NEXT_BAR"); realized_r.append(np.nan); entry_idx.append(ent); continue
        side=int(positions[i]); entry=float(o[ent]); stop=float(stops[i]); target=float(targets[i])
        if not np.isfinite(stop) or (side>0 and stop>=entry) or (side<0 and stop<=entry):
            y.append(np.nan); exit_reason.append("INVALID_NEXT_OPEN"); realized_r.append(np.nan); entry_idx.append(ent); continue
        risk=abs(entry-stop)
        if not np.isfinite(target) or side*(target-entry)<=0:
            target=entry+side*2.0*risk
        outcome=None; reason="CENSORED"; r=np.nan
        # Preserve current AlgoAgentX trade contract: entry on next open;
        # stop/target evaluation starts on the following completed bar.
        end=min(n, ent+max_horizon+1)
        for j in range(ent+1, end):
            hit_sl = l[j] <= stop if side>0 else h[j] >= stop
            hit_tp = h[j] >= target if side>0 else l[j] <= target
            if hit_sl or hit_tp:
                if hit_sl:  # STOP_FIRST
                    outcome=0; reason="SL"; r=-1.0
                else:
                    outcome=1; reason="TP"; r=(abs(target-entry)/risk)
                break
        y.append(np.nan if outcome is None else outcome)
        exit_reason.append(reason); realized_r.append(r); entry_idx.append(ent)
    return np.asarray(y,dtype=float), np.asarray(exit_reason,dtype=object), np.asarray(realized_r,dtype=float), np.asarray(entry_idx,dtype=int)


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    ap.add_argument("--out-dir", type=Path, default=ROOT/"models"/"v96_bos_replacement_v1")
    ap.add_argument("--max-horizon", type=int, default=1000)
    args=ap.parse_args()
    t0=time.time(); args.out_dir.mkdir(parents=True,exist_ok=True)
    mod=load_source(args.source)
    raw=pd.read_csv(args.data).rename(columns={"timestamp":"Date","open":"Open","high":"High","low":"Low","close":"Close","volume":"Volume"})
    bos=mod.v95_build_smc_additions(raw, baseline_positions=np.zeros(len(raw),dtype=np.int8), warmup_m5_bars=80_000, target_rr=2.0, enabled_families=("BOS_RETEST",))
    features, rows=build_features(raw,bos)
    y,reason,r,entry_idx=label_candidates(raw,bos,rows,max_horizon=args.max_horizon)
    dates=pd.to_datetime(raw.Date.iloc[rows],utc=True)
    valid=np.isfinite(y) & features.notna().all(axis=1).to_numpy()
    frame=features.loc[valid].reset_index(drop=True)
    yy=y[valid].astype(int)
    rr=r[valid]
    dd=dates[valid]
    years=dd.dt.year.to_numpy()
    train=years<=2024
    val=years==2025
    test=years>=2026
    if min(train.sum(),val.sum(),test.sum())<100:
        raise RuntimeError(f"Insufficient chronological samples train={train.sum()} val={val.sum()} test={test.sum()}")
    if len(np.unique(yy[train]))<2:
        raise RuntimeError("Training split needs both outcome classes")
    model=CatBoostClassifier(iterations=600,depth=6,learning_rate=0.035,loss_function="Logloss",
        eval_metric="AUC",l2_leaf_reg=6.0,random_seed=20261201,verbose=False,
        thread_count=4,allow_writing_files=False)
    model.fit(frame.loc[train],yy[train],eval_set=(frame.loc[val],yy[val]),early_stopping_rounds=60,verbose=False)
    pval=model.predict_proba(frame.loc[val])[:,1]
    ptest=model.predict_proba(frame.loc[test])[:,1]
    thresholds=np.round(np.arange(0.40,0.91,0.025),3)
    curves=[]
    for th in thresholds:
        sel=pval>=th
        curves.append({"threshold":float(th),"count":int(sel.sum()),"win_rate":float(yy[val][sel].mean()) if sel.any() else None,
                       "mean_R":float(rr[val][sel].mean()) if sel.any() else None})
    viable=[x for x in curves if x["count"]>=25]
    best=max(viable,key=lambda x:(x["mean_R"],x["count"])) if viable else None
    threshold=float(best["threshold"]) if best else 0.5
    sel=ptest>=threshold
    def metrics(ys, probs):
        return {"samples":int(len(ys)),"positive_rate":float(ys.mean()),
                "roc_auc":float(roc_auc_score(ys,probs)) if len(np.unique(ys))>1 else None,
                "average_precision":float(average_precision_score(ys,probs)) if len(np.unique(ys))>1 else None,
                "log_loss":float(log_loss(ys,probs,labels=[0,1])),
                "brier":float(brier_score_loss(ys,probs))}
    val_metric=metrics(yy[val],pval)
    test_metric=metrics(yy[test],ptest)
    model_path=args.out_dir/"v96_bos_replacement_v1.cbm"; model.save_model(str(model_path))
    schema={"model_version":"V96_BOS_REPLACEMENT_CATBOOST_V1","features":FEATURES,
            "training_source_sha256":hashlib.sha256(args.source.read_bytes()).hexdigest(),
            "training_data_sha256":hashlib.sha256(args.data.read_bytes()).hexdigest(),
            "target":"TP_FIRST_BEFORE_SL_WITHIN_HORIZON","stop_first":True,"entry":"NEXT_OPEN",
            "entry_bar_exit":"EXCLUDED","target_rr":2.0,"max_horizon_bars":args.max_horizon,
            "train_years":"<=2024","validation_year":"2025","locked_holdout_years":">=2026",
            "selected_threshold_from_validation":threshold,"training_rows":int(train.sum()),
            "validation_rows":int(val.sum()),"holdout_rows":int(test.sum()),
            "censored_or_invalid_candidates":int((~valid).sum()),
            "candidate_rows_total":int(len(rows)),"raw_bos_candidates":int(len(rows)),
            "allowlist_events_not_used_as_labels":True}
    (args.out_dir/"feature_schema.json").write_text(json.dumps(schema,indent=2))
    audit={"schema":schema,"validation_metrics":val_metric,"holdout_metrics":test_metric,
           "validation_threshold_curve":curves,"holdout_selected":{
               "threshold":threshold,"count":int(sel.sum()),"win_rate":float(yy[test][sel].mean()) if sel.any() else None,
               "mean_R":float(rr[test][sel].mean()) if sel.any() else None,
               "median_R":float(np.median(rr[test][sel])) if sel.any() else None},
           "feature_importance":{k:float(v) for k,v in zip(FEATURES,model.get_feature_importance())},
           "elapsed_s":round(time.time()-t0,2),"status":"RESEARCH_MODEL_NOT_APPROVED"}
    (args.out_dir/"training_audit.json").write_text(json.dumps(audit,indent=2))
    print(json.dumps(audit,indent=2))

if __name__=="__main__":
    main()
