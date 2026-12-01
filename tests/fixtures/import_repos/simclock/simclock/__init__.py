"""A clock that prints its ticks while the simulation runs."""


class Env:
    def __init__(self):
        self.now = 0

    def run(self, until):
        while self.now < until:
            print("tick", self.now)
            self.now += 1
