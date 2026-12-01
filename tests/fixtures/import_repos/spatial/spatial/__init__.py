"""A stateful library: build an index, insert boxes, then query it (several steps, one use case)."""


class Index:
    """Boxes are (xmin, ymin, xmax, ymax)."""

    def __init__(self):
        self._boxes = {}

    def insert(self, id, box):
        self._boxes[id] = tuple(box)

    def intersection(self, box):
        """Ids of the stored boxes that overlap `box`."""
        x0, y0, x1, y1 = box
        for i, (a0, b0, a1, b1) in sorted(self._boxes.items()):
            if a0 <= x1 and x0 <= a1 and b0 <= y1 and y0 <= b1:
                yield i
