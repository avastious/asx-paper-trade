"""Out-of-sample error metrics. Returns are log returns; errors are reported in basis points."""
import numpy as np

BPS = 1e4


def evaluate(actual: np.ndarray, pred: np.ndarray, lo: np.ndarray, hi: np.ndarray) -> dict:
    """MAE/RMSE (bps), R-squared vs the zero-return prediction, hit rate and band coverage.

    r2_vs_zero = 1 - SSE(pred) / SSE(0), i.e. measured against predicting no move
    from the dividend-adjusted previous close (so that baseline scores 0 by definition).
    Hit rate counts only days where both the actual and the predicted move are non-zero;
    actual-zero and predicted-zero days are counted separately.
    """
    actual, pred, lo, hi = (np.asarray(a, dtype=float) for a in (actual, pred, lo, hi))
    n = len(actual)
    if n == 0:
        return {"n": 0}
    err = actual - pred
    sse_zero = np.sum(actual**2)
    signed = (actual != 0) & (pred != 0)
    hits = np.sign(actual[signed]) == np.sign(pred[signed])
    return {
        "n": n,
        "mae_bps": np.mean(np.abs(err)) * BPS,
        "rmse_bps": np.sqrt(np.mean(err**2)) * BPS,
        "r2_vs_zero": 1 - np.sum(err**2) / sse_zero if sse_zero > 0 else np.nan,
        "hit_rate": hits.mean() if signed.any() else np.nan,
        "n_hit_eval": int(signed.sum()),
        "n_actual_zero": int((actual == 0).sum()),
        "n_pred_zero": int((pred == 0).sum()),
        "coverage_80": np.mean((actual >= lo) & (actual <= hi)),
    }
