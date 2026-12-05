"""Build the single-function "lite" backend for Vercel into build/vercel-api/.

Vercel's Python functions can't hold PyTorch + the e5 embedding model, so this bundle runs the
real gateway, ML classifier, escalation gate and Gemini generator in ONE function, and swaps the
dense retriever for a pre-fitted TF-IDF index over data/kb_train.csv (built here, offline).
Nothing in services/ is modified: each service's `app` package is copied under a new name.

    python scripts/build_vercel_api.py && cd build/vercel-api && vercel deploy --prod
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "build" / "vercel-api"
SRC = ROOT / "deploy" / "vercel"


def clean(s) -> str:
    import sys
    sys.path.insert(0, str(ROOT / "shared"))
    from sentinel_core.text import clean as c
    return c(s)


def main() -> None:
    if OUT.exists():  # keep the Vercel project link (.vercel/) across rebuilds
        for p in OUT.iterdir():
            if p.name != ".vercel":
                shutil.rmtree(p) if p.is_dir() else p.unlink()
    OUT.mkdir(parents=True)
    ign = shutil.ignore_patterns("__pycache__", "*.pyc")
    for svc in ("gateway", "ml", "rag", "orchestrator"):
        shutil.copytree(ROOT / "services" / svc / "app", OUT / f"{svc}_svc", ignore=ign)
    shutil.copytree(ROOT / "shared" / "sentinel_core", OUT / "sentinel_core", ignore=ign)
    shutil.copy(SRC / "entry.py", OUT / "index.py")
    for f in ("requirements.txt", "vercel.json", ".vercelignore"):
        shutil.copy(SRC / f, OUT / f)
    art = OUT / "artifacts"
    art.mkdir()
    shutil.copy(ROOT / "research" / "ml" / "artifacts" / "model.joblib", art / "model.joblib")
    shutil.copy(ROOT / "eval" / "results" / "latest.json", art / "eval_latest.json")

    # ---- TF-IDF knowledge base (replaces the e5 + FAISS index) ----
    df = pd.read_csv(ROOT / "data" / "kb_train.csv").fillna("")
    for col in ("subject", "body", "answer"):
        df[col] = df[col].map(clean)
    df = df[df["answer"] != ""].reset_index(drop=True)
    vec = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=2, max_features=200_000, dtype=np.float32)
    X = vec.fit_transform((df["subject"] + "\n" + df["body"]).tolist()).tocsr()
    rows = []
    for r in df.itertuples(index=False):
        rows.append({
            "ticket_id": str(r.ticket_id), "subject": str(r.subject)[:300], "body": str(r.body)[:600],
            "answer": str(r.answer)[:1200], "language": str(r.language) or None, "type": str(r.type) or None,
            "queue": str(r.queue) or None, "priority": str(r.priority) or None,
            "tags": [str(getattr(r, f"tag_{n}")) for n in range(1, 9) if str(getattr(r, f"tag_{n}"))],
        })

    # Calibrate the gate's retrieval thresholds for TF-IDF scores (sqrt of cosine) so the share of
    # holdout tickets flagged matches the e5 calibration (~3% low-similarity, ~1% no-precedent).
    test = pd.read_csv(ROOT / "data" / "test_inputs.csv").fillna("")
    Q = vec.transform((test["subject"].map(clean) + "\n" + test["body"].map(clean)).tolist())
    top = np.sqrt(np.clip((Q @ X.T).max(axis=1).toarray().ravel(), 0, 1))
    cal = {"GATE_MIN_RETRIEVAL": round(float(np.percentile(top, 3)), 3),
           "GATE_NO_PRECEDENT": round(float(np.percentile(top, 1)), 3),
           "median_top1": round(float(np.median(top)), 3), "n_kb": len(rows)}
    joblib.dump({"vectorizer": vec, "X": X, "rows": rows, "calibration": cal}, art / "kb_tfidf.joblib", compress=3)
    (art / "calibration.json").write_text(json.dumps(cal, indent=2))
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file()) / 1e6
    print(f"built {OUT} ({size:.1f} MB); KB={len(rows)}; calibration={cal}")


if __name__ == "__main__":
    main()
