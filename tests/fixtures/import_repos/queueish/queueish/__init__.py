"""Queue staffing (Erlang C) and a seasonal naive forecaster."""
import math


class ErlangC:
    """A queue: transactions per interval, average handling time and answer target (minutes)."""

    def __init__(self, transactions, aht, asa, interval=30, shrinkage=0.0):
        self.transactions, self.aht, self.asa = transactions, aht, asa
        self.interval, self.shrinkage = interval, shrinkage

    def _service_level(self, n, intensity):
        top = intensity ** n / math.factorial(n) * n / (n - intensity)
        wait = top / (sum(intensity ** k / math.factorial(k) for k in range(n)) + top)
        return 1 - wait * math.exp(-(n - intensity) * self.asa / self.aht)

    def required_positions(self, service_level, max_occupancy=1.0):
        intensity = self.transactions * self.aht / self.interval
        n = max(1, math.ceil(intensity + 1e-9))
        while self._service_level(n, intensity) < service_level or intensity / n > max_occupancy:
            n += 1
        return {"raw_positions": n, "positions": math.ceil(n / (1 - self.shrinkage)),
                "service_level": round(self._service_level(n, intensity), 4)}


class Forecaster:
    """Repeats the last season."""

    def __init__(self, season_length):
        self.season_length = season_length
        self.history = []

    def fit(self, y):
        self.history = list(y)
        return self

    def predict(self, h):
        season = self.history[-self.season_length:]
        return [season[i % len(season)] for i in range(h)]
