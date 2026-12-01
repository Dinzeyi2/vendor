"""A class-based library: the work happens in a method of an object built with settings."""


def show_versions():
    """Print version information."""
    print("greeter 1.0.0")


class Greeter:
    """Greets people with a configurable greeting."""

    def __init__(self, greeting):
        self.greeting = greeting

    def greet(self, name):
        """Greet someone by name."""
        return f"{self.greeting}, {name}!"
