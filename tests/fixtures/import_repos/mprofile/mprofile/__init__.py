"""Matrix profile (STUMPY-style): for every window, the z-normalized distance to its nearest
neighbour elsewhere in the series, and that neighbour's index."""
import numpy as np


def stump(T_A, m):
    T = np.asarray(T_A, dtype=float)
    windows = np.lib.stride_tricks.sliding_window_view(T, m)
    mu = windows.mean(axis=1, keepdims=True)
    sd = windows.std(axis=1, keepdims=True)
    sd[sd == 0] = 1.0
    Z = (windows - mu) / sd
    n, excl = len(Z), max(1, m // 4)
    out = []
    for i in range(n):
        d = np.sqrt(((Z - Z[i]) ** 2).sum(axis=1))
        d[max(0, i - excl):i + excl + 1] = np.inf
        j = int(np.argmin(d))
        out.append([float(d[j]), j])
    return np.array(out, dtype=object)
