import time


def scale(values, factor):
    """Multiply every value by factor."""
    return [v * factor for v in values]


def benchmark(seconds):
    """Burn time (the README's expensive example)."""
    time.sleep(seconds)
    return seconds
