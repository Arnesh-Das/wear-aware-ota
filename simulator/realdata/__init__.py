"""Real-data track: failure prediction on the Alibaba SSD field dataset, and an "organic"
fleet simulator built on real drives and the learned risk instead of the hand-made wear model.

Pipeline (run from simulator/, in order):
    python -m realdata.prepare_alibaba     # stream the zips, audit SMART coverage, sample drives
    python -m realdata.features            # drive-day features, labels, disk+time split
    python -m realdata.train_gbm           # LightGBM, 5 seeds
    python -m realdata.train_lstm          # LSTM on 30-day sequences (long run, resumable)
    python -m realdata.evaluate            # metrics, baselines, SHAP importance, figures
    python -m realdata.organic_sim         # rollout Monte Carlo on real drives + learned risk
"""
