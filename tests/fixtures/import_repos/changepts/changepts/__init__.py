"""Change-point detection, fit -> predict, with a random test-signal generator (ruptures-style)."""
import numpy as np


def pw_constant(n_samples=200, dim=1, n_bkps=1, noise_std=1.0):
    """A random piecewise-constant signal and its true change points."""
    bkps = [n_samples * (i + 1) // (n_bkps + 1) for i in range(n_bkps)] + [n_samples]
    signal, start = np.zeros((n_samples, dim)), 0
    for end in bkps:
        signal[start:end] = np.random.uniform(-10, 10, size=dim)
        start = end
    return signal + np.random.normal(0, noise_std, size=signal.shape), bkps


class Pelt:
    def __init__(self, model="l2"):
        self.model = model

    def fit(self, signal):
        self.signal = np.asarray(signal, dtype=float).reshape(len(signal), -1)
        return self

    def predict(self, pen=1.0):
        """End indices of the segments: a change where the mean jumps by more than `pen`."""
        x = self.signal.mean(axis=1)
        jump = np.zeros(len(x))
        for i in range(5, len(x) - 4):
            jump[i] = abs(x[i:i + 5].mean() - x[i - 5:i].mean())
        out = [i for i in range(5, len(x) - 4)
               if jump[i] > pen and jump[i] == jump[max(0, i - 5):i + 6].max()]   # the peak of each jump
        return out + [len(x)]
