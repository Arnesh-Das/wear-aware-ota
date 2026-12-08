"""LSTM failure predictor on 30-day SMART sequences (CPU, resumable).

Same samples, labels and split as the LightGBM model (prepared/features.parquet), but the
input is the raw daily history: for each sample day, the previous SEQ_DAYS days of every
chosen SMART column, transformed with sign(x) * log1p(|x|), standardised on training rows,
plus a missing-value mask channel per column. Windows are gathered per batch from one compact
array of daily values, so memory stays at the size of the daily data, not of all windows.

Training: each epoch uses all positive training samples and a fresh random draw of 4x as many
negatives; early stopping on validation PR-AUC; a checkpoint after every epoch, so a long run
can be stopped and resumed with the same command.

    python -m realdata.train_lstm                 # up to 30 epochs, or --hours limit
    python -m realdata.train_lstm --hours 20      # stop after 20 h (resume later)

Output: prepared/lstm.pt (checkpoint), prepared/lstm_pred.parquet (val + test, p_lstm),
        results_realdata/lstm_log.csv (per-epoch loss and validation PR-AUC)
"""

from __future__ import annotations

import argparse
import os
import time

import numpy as np
import pandas as pd
import pyarrow.dataset as pads
import torch
from sklearn.metrics import average_precision_score, roc_auc_score
from torch import nn

from .common import OUT, SEEDS, SEQ_DAYS, WORK, ensure_dirs, population_weights

NEG_PER_POS = 4
BATCH = 512


class Net(nn.Module):
    def __init__(self, n_in: int, n_models: int, hidden: int = 64):
        super().__init__()
        self.lstm = nn.LSTM(n_in, hidden, num_layers=2, dropout=0.2, batch_first=True)
        self.emb = nn.Embedding(n_models, 4)
        self.head = nn.Sequential(nn.Linear(hidden + 4, 32), nn.ReLU(), nn.Linear(32, 1))

    def forward(self, x: torch.Tensor, model_idx: torch.Tensor) -> torch.Tensor:
        out, _ = self.lstm(x)
        return self.head(torch.cat([out[:, -1], self.emb(model_idx)], dim=1)).squeeze(1)


def build_arrays():
    feats = (WORK / "feature_columns.txt").read_text().split("\n")
    cols = [c for c in feats if "__" not in c and c != "age_rows"]
    samples = pd.read_parquet(WORK / "features.parquet", columns=["model", "disk_id", "ds", "y", "split",
                                                                  "days_to_fail", "age_rows", "failure_date"])
    keep = samples[["model", "disk_id"]].drop_duplicates()
    daily = pads.dataset(WORK / "smart", format="parquet").to_table(
        columns=["model", "disk_id", "ds"] + cols).to_pandas()
    daily = daily.merge(keep, on=["model", "disk_id"]).sort_values(["model", "disk_id", "ds"])
    daily = daily.reset_index(drop=True)

    x = daily[cols].to_numpy(dtype=np.float32)
    x = np.sign(x) * np.log1p(np.abs(x))
    train_keys = samples.loc[samples.split == "train", ["model", "disk_id"]].drop_duplicates()
    tr_rows = daily.merge(train_keys.assign(_t=1), on=["model", "disk_id"], how="left")["_t"].eq(1).to_numpy()
    mu = np.nanmean(x[tr_rows], axis=0)
    sd = np.nanstd(x[tr_rows], axis=0) + 1e-6
    miss = np.isnan(x)
    x = np.where(miss, 0.0, (x - mu) / sd).astype(np.float32)
    A = np.concatenate([x, miss.astype(np.float32)], axis=1)

    first = daily.groupby(["model", "disk_id"], sort=False).cumcount().to_numpy()
    disk_start = np.arange(len(daily)) - first          # index of each row's disk's first day
    daily["pos"] = np.arange(len(daily))
    samples = samples.merge(daily[["model", "disk_id", "ds", "pos"]], on=["model", "disk_id", "ds"])
    models = sorted(samples.model.unique())
    samples["model_idx"] = samples.model.map({m: i for i, m in enumerate(models)}).astype(np.int64)
    print(f"[lstm] {len(cols)} columns x {SEQ_DAYS} days (+ mask) = input {A.shape[1]}, "
          f"daily array {A.nbytes / 1e9:.2f} GB, {len(samples):,} samples")
    return A, disk_start, samples, len(models)


def windows(A: np.ndarray, disk_start: np.ndarray, pos: np.ndarray) -> torch.Tensor:
    offs = np.arange(-SEQ_DAYS + 1, 1)
    idx = pos[:, None] + offs[None, :]
    valid = idx >= disk_start[pos][:, None]             # do not reach into the previous disk
    w = A[np.where(valid, idx, 0)]
    w[~valid] = 0.0
    return torch.from_numpy(w)


def predict(net: Net, A, disk_start, part: pd.DataFrame) -> np.ndarray:
    net.eval()
    out = []
    with torch.no_grad():
        for i in range(0, len(part), 4096):
            b = part.iloc[i:i + 4096]
            logits = net(windows(A, disk_start, b.pos.to_numpy()), torch.from_numpy(b.model_idx.to_numpy()))
            out.append(torch.sigmoid(logits).numpy())
    return np.concatenate(out) if out else np.array([])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--hours", type=float, default=0, help="stop after this many hours (0 = no limit)")
    ap.add_argument("--patience", type=int, default=5)
    ap.add_argument("--fresh", action="store_true", help="ignore an existing checkpoint")
    args = ap.parse_args()
    ensure_dirs()
    torch.set_num_threads(os.cpu_count() or 4)
    torch.manual_seed(SEEDS[0])
    rng = np.random.default_rng(SEEDS[0])

    A, disk_start, samples, n_models = build_arrays()
    tr = samples[samples.split == "train"]
    va = samples[samples.split == "val"]
    va_eval = va.sample(min(200_000, len(va)), random_state=SEEDS[0])
    pos_tr, neg_tr = tr[tr.y == 1], tr[tr.y == 0]

    net = Net(A.shape[1], n_models)
    opt = torch.optim.Adam(net.parameters(), lr=1e-3)
    lossf = nn.BCEWithLogitsLoss()
    ckpt = WORK / "lstm.pt"
    state = dict(epoch=0, best_ap=-1.0, bad=0, log=[])
    if ckpt.exists() and not args.fresh:
        saved = torch.load(ckpt, weights_only=False)
        net.load_state_dict(saved["net"])
        opt.load_state_dict(saved["opt"])
        state = saved["state"]
        rng = np.random.default_rng([SEEDS[0], state["epoch"]])
        print(f"[lstm] resumed after epoch {state['epoch']} (best val PR-AUC {state['best_ap']:.4f})")

    t_start = time.time()
    while state["epoch"] < args.epochs and state["bad"] < args.patience:
        if args.hours and time.time() - t_start > args.hours * 3600:
            print("[lstm] time limit reached; run the same command again to resume")
            break
        t0 = time.time()
        net.train()
        neg = neg_tr.iloc[rng.choice(len(neg_tr), min(len(neg_tr), NEG_PER_POS * len(pos_tr)), replace=False)]
        epoch = pd.concat([pos_tr, neg]).sample(frac=1.0, random_state=int(rng.integers(1 << 31)))
        total = 0.0
        for i in range(0, len(epoch), BATCH):
            b = epoch.iloc[i:i + BATCH]
            logits = net(windows(A, disk_start, b.pos.to_numpy()), torch.from_numpy(b.model_idx.to_numpy()))
            loss = lossf(logits, torch.from_numpy(b.y.to_numpy().astype(np.float32)))
            opt.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            total += loss.item() * len(b)
        p = predict(net, A, disk_start, va_eval)
        ap_val = average_precision_score(va_eval.y, p)
        state["epoch"] += 1
        state["log"].append([state["epoch"], total / len(epoch), ap_val, time.time() - t0])
        if ap_val > state["best_ap"]:
            state["best_ap"], state["bad"] = ap_val, 0
            torch.save(net.state_dict(), WORK / "lstm_best.pt")
        else:
            state["bad"] += 1
        torch.save(dict(net=net.state_dict(), opt=opt.state_dict(), state=state), ckpt)
        print(f"[lstm] epoch {state['epoch']}: loss {total / len(epoch):.4f}, val PR-AUC {ap_val:.4f} "
              f"({time.time() - t0:.0f} s){' best' if state['bad'] == 0 else ''}")

    pd.DataFrame(state["log"], columns=["epoch", "train_loss", "val_pr_auc", "seconds"]).to_csv(
        OUT / "lstm_log.csv", index=False)
    if not (WORK / "lstm_best.pt").exists():
        return
    net.load_state_dict(torch.load(WORK / "lstm_best.pt", weights_only=True))
    ev = samples[samples.split.isin(["val", "test"])].copy()
    ev["p_lstm"] = predict(net, A, disk_start, ev)
    ev[["model", "disk_id", "ds", "y", "days_to_fail", "split", "p_lstm"]].to_parquet(
        WORK / "lstm_pred.parquet", index=False)
    grid, weight = population_weights(ev)
    sel = (ev.split == "test").to_numpy() & grid
    te, w = ev[sel], weight[sel]
    print(f"[lstm] test ROC-AUC {roc_auc_score(te.y, te.p_lstm, sample_weight=w):.4f}, PR-AUC "
          f"{average_precision_score(te.y, te.p_lstm, sample_weight=w):.4f} "
          "(best epoch by validation; real-population weights)")


if __name__ == "__main__":
    main()
