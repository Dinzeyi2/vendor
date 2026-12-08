"""Cognex Scheduling: rule blocks -> a schedule that keeps every hard rule (CP-SAT). Native Cognex code.

- `rules.py`: the rule blocks (JSON schemas, plain words, which slots a rule covers)
- `problem.py`: a request (people, resources, slots, rules) validated into a Problem
- `solve.py`: the CP-SAT model and `build`
- `check.py`: an independent checker for every returned schedule (no CP-SAT)
"""
