import numpy as np


class KalmanFilter:
    """Linear Kalman filter with state size dim_x and measurement size dim_z."""

    def __init__(self, dim_x, dim_z):
        self.dim_x, self.dim_z = dim_x, dim_z
        self.x = np.zeros((dim_x, 1))
        self.P = np.eye(dim_x)
        self.F = np.eye(dim_x)
        self.H = np.zeros((dim_z, dim_x))
        self.R = np.eye(dim_z)
        self.Q = np.eye(dim_x) * 0.01

    def predict(self):
        """Project the state forward one step."""
        self.x = self.F @ self.x
        self.P = self.F @ self.P @ self.F.T + self.Q

    def update(self, z):
        """Correct the state with measurement z."""
        z = np.asarray(z, dtype=float).reshape(self.dim_z, 1)
        y = z - self.H @ self.x
        S = self.H @ self.P @ self.H.T + self.R
        K = self.P @ self.H.T @ np.linalg.inv(S)
        self.x = self.x + K @ y
        self.P = (np.eye(self.dim_x) - K @ self.H) @ self.P

    def batch_filter(self, zs):
        """Run predict/update over every measurement in zs; returns the filtered states (n, dim_x)."""
        out = []
        for z in zs:
            self.predict()
            self.update(z)
            out.append(self.x.ravel().copy())
        return np.array(out)


class Rating:
    """A skill rating (trueskill-style): mean mu and uncertainty sigma."""

    def __init__(self, mu=25.0, sigma=8.333):
        self.mu, self.sigma = float(mu), float(sigma)

    def __repr__(self):
        return f"Rating(mu={self.mu:.3f}, sigma={self.sigma:.3f})"


def rate_1vs1(winner: Rating, loser: Rating, k: float = 4.0):
    """New ratings after `winner` beats `loser`."""
    return (Rating(winner.mu + k * loser.sigma / 8.333, winner.sigma * 0.95),
            Rating(loser.mu - k * winner.sigma / 8.333, loser.sigma * 0.95))


class MovingAverage:
    """Trailing moving average over a fixed window."""

    def __init__(self, window: int):
        self.window = window

    def smooth(self, values: list[float]) -> list[float]:
        """The average of each value and the window-1 values before it."""
        out = []
        for i in range(len(values)):
            part = values[max(0, i - self.window + 1):i + 1]
            out.append(sum(part) / len(part))
        return out


def win_probability(a: Rating, b: Rating) -> float:
    """Chance that player a beats player b."""
    import math
    return round(1 / (1 + math.exp(-(a.mu - b.mu) / math.sqrt(a.sigma ** 2 + b.sigma ** 2))), 4)
