"""LightGBM failure predictor on real SSD SMART data, 5 seeds.

Trains on the train split, stops early on the validation disks, predicts validation and test.
Importance comes from SHAP values (LightGBM's own pred_contrib), averaged as mean |SHAP| per
feature and summed per signal family (reserve / ecc / pe_fail / wear / usage / other).

Output:
  prepared/gbm_pred.parquet           val+test rows: model, disk_id, ds, y, days_to_fail, split, p_gbm
  prepared/gbm_seed<k>.txt            the boosted models
  results_realdata/gbm_metrics.csv    ROC-AUC and PR-AUC per seed (test, real-population weights)
  results_realdata/gbm_importance.csv mean |SHAP| per feature and family
"""

from __future__ import annotations

import time

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

from .common import OUT, SEEDS, WORK, ensure_dirs, family_of, population_weights

PARAMS = dict(objective="binary", learning_rate=0.03, num_leaves=63, min_data_in_leaf=200,
              feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1, lambda_l2=1.0,
              verbose=-1, num_threads=0)


def load() -> tuple[pd.DataFrame, list[str]]:
    df = pd.read_parquet(WORK / "features.parquet")
    feats = (WORK / "feature_columns.txt").read_text().split("\n")
    df["model_cat"] = df["model"].astype("category")
    return df, feats + ["model_cat"]


def main() -> None:
    ensure_dirs()
    df, feats = load()
    tr, va = df[df.split == "train"], df[df.split == "val"]
    ev = df[df.split.isin(["val", "test"])].copy()
    pos_weight = float((tr.y == 0).sum() / max((tr.y == 1).sum(), 1))
    print(f"[gbm] train {len(tr):,} rows ({int(tr.y.sum()):,} positive), val {len(va):,}, "
          f"test {int((df.split == 'test').sum()):,}; positive weight {pos_weight:.1f}")

    dtrain = lgb.Dataset(tr[feats], tr.y, categorical_feature=["model_cat"], free_raw_data=False)
    dval = lgb.Dataset(va[feats], va.y, reference=dtrain, categorical_feature=["model_cat"])
    grid, weight = population_weights(ev)
    preds, rows, shap_sum = [], [], None
    for k, seed in enumerate(SEEDS):
        t0 = time.time()
        params = dict(PARAMS, seed=seed, scale_pos_weight=pos_weight)
        booster = lgb.train(params, dtrain, num_boost_round=4000, valid_sets=[dval],
                            callbacks=[lgb.early_stopping(150, verbose=False)])
        booster.save_model(str(WORK / f"gbm_seed{k}.txt"))
        p = booster.predict(ev[feats], num_iteration=booster.best_iteration)
        preds.append(p)
        te = (ev.split == "test").to_numpy()
        sel = te & grid                                   # real-population weighting, see common.py
        auc = roc_auc_score(ev.y[sel], p[sel], sample_weight=weight[sel])
        ap = average_precision_score(ev.y[sel], p[sel], sample_weight=weight[sel])
        rows.append([seed, booster.best_iteration, round(auc, 4), round(ap, 4), round(time.time() - t0, 1)])
        print(f"[gbm] seed {seed}: {booster.best_iteration} trees, test ROC-AUC {auc:.4f}, PR-AUC {ap:.4f} "
              f"({time.time() - t0:.0f} s)")

        sample = ev[te].sample(min(50_000, int(te.sum())), random_state=seed)
        contrib = booster.predict(sample[feats], num_iteration=booster.best_iteration, pred_contrib=True)
        s = np.abs(contrib[:, :-1]).mean(axis=0)          # last column is the bias term
        shap_sum = s if shap_sum is None else shap_sum + s

    ev["p_gbm"] = np.mean(preds, axis=0)
    ev[["model", "disk_id", "ds", "y", "days_to_fail", "split", "p_gbm"]].to_parquet(
        WORK / "gbm_pred.parquet", index=False)
    pd.DataFrame(rows, columns=["seed", "trees", "test_roc_auc", "test_pr_auc", "train_s"]).to_csv(
        OUT / "gbm_metrics.csv", index=False)

    imp = pd.DataFrame({"feature": feats, "mean_abs_shap": shap_sum / len(SEEDS)})
    imp["family"] = [("model" if f == "model_cat" else family_of(f)) for f in imp.feature]
    imp = imp.sort_values("mean_abs_shap", ascending=False)
    imp.to_csv(OUT / "gbm_importance.csv", index=False)
    fam = imp.groupby("family")["mean_abs_shap"].sum().sort_values(ascending=False)
    print("[gbm] importance by signal family (sum of mean |SHAP|):")
    for f, v in fam.items():
        print(f"    {f:8s} {v:.4f}  ({100 * v / fam.sum():.1f} %)")
    print("[gbm] top 10 features: " + ", ".join(imp.feature.head(10)))


if __name__ == "__main__":
    main()
