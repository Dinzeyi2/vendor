def ratio(a, b):
    """Percent of equal positions."""
    n = max(len(a), len(b)) or 1
    return round(100 * sum(x == y for x, y in zip(a, b)) / n)
