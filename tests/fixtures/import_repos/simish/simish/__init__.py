"""A tiny discrete-event clock, like a simulation environment."""


class Clock:
    def run(self, until=None):
        """Run the simulation until the given time; returns what happened."""
        stop = 3 if until is None else until
        return [f"tick {t}" for t in range(int(stop))]
