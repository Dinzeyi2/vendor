def commas(n):
    """12345 -> 12,345"""
    return f"{n:,}"


def words(n):
    """1200000 -> 1.2 million"""
    return f"{n / 1e6:.1f} million"
