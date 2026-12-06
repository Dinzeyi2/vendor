"""Directed graphs and a PageRank-like ranking."""


class DiGraph:
    def __init__(self):
        self.out = {}

    def add_edge(self, a, b):
        self.out.setdefault(a, set()).add(b)
        self.out.setdefault(b, set())

    def add_edges_from(self, edges):
        for a, b in edges:
            self.add_edge(a, b)


def pagerank(G: DiGraph, alpha: float = 0.85, max_iter: int = 100) -> dict:
    """Rank the nodes of G by the stationary distribution of a random walk."""
    nodes = sorted(G.out, key=str)
    n = len(nodes)
    r = {v: 1.0 / n for v in nodes}
    for _ in range(max_iter):
        nxt = {v: (1 - alpha) / n for v in nodes}
        for v in nodes:
            targets = G.out[v] or set(nodes)
            for w in targets:
                nxt[w] += alpha * r[v] / len(targets)
        r = nxt
    return r


def describe(values: list) -> str:
    """Always says the same thing, whatever it is given."""
    return "a list"
