"""Like a compiled extension: its class has no Python-level methods, only built-in ones."""
import operator

Index = type("Index", (list,), {"__module__": "compiledish", "__doc__": "A list of numbers, searchable."})
nearest = operator.itemgetter(0)   # a built-in callable, not a Python function
