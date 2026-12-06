"""A routing-like model: adding a depot returns a library object; the cost is a number."""


class Depot:
    def __init__(self, x: float, y: float):
        self.x, self.y = x, y


class Model:
    def __init__(self):
        self.depots = []

    def add_depot(self, x: float, y: float) -> Depot:
        """Add a depot to the model and return it."""
        d = Depot(x, y)
        self.depots.append(d)
        return d


def penalised_cost(distances: list, penalty: float) -> float:
    """Total distance plus a penalty."""
    return float(sum(distances)) + penalty
