def similarity(a, b):
    """Percent of positions where the two strings agree."""
    n = max(len(a), len(b)) or 1
    return round(100 * sum(x == y for x, y in zip(a, b)) / n)
