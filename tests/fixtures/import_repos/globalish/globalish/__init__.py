"""Scores that depend on a global setting, like libraries with a global environment."""
_SETTINGS = {"mu": 25.0}


def setup(mu: float = 25.0) -> None:
    """Change the global setting every later call uses."""
    _SETTINGS["mu"] = mu


def score(points: float) -> float:
    """The points scaled by the global setting."""
    return points * _SETTINGS["mu"]
