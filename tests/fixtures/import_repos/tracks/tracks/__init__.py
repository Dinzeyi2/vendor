"""Track files: one "lat,lon" point per line."""


class Track:
    def __init__(self, fh):
        self.points = [tuple(float(v) for v in line.split(",")) for line in fh if line.strip()]
        self._fh = fh

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._fh.close()


def open(path):  # noqa: A001 - the library's own reader
    import builtins
    return Track(builtins.open(path, encoding="utf-8"))
