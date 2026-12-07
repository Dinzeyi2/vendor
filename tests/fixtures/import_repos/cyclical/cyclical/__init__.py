"""Holidays whose classes refer to each other in their constructors' type hints (like vacanza/holidays)."""
from typing import Dict, List, Optional


class Rule:
    def __init__(self, calendar: "Calendar", name: str = "holiday", observed: Optional["Rule"] = None):
        self.calendar, self.name, self.observed = calendar, name, observed


class Calendar(dict):
    def __init__(self, years: Optional[List[int]] = None, parent: Optional["Calendar"] = None,
                 rules: Optional[List[Rule]] = None, country: str = "US"):
        super().__init__()
        self.country, self.parent, self.rules = country, parent, rules or []
        for y in years or []:
            self[f"{y}-12-25"] = "Christmas Day"
            self[f"{y}-01-01"] = "New Year's Day"


def country_holidays(country: str, years: List[int]) -> Dict[str, str]:
    """{ISO date: holiday name} for a country and years."""
    return dict(sorted(Calendar(years=years, country=country).items()))
