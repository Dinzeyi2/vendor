"""A library with global state: later README examples change what earlier ones return."""
WORDS = {"en": ["a", "the", "of"], "fr": ["le", "la", "de"]}
FILTERS = []


def words(language):
    """Stop words of a language, after the registered filters."""
    out = WORDS[language]
    for f in FILTERS:
        out = [w for w in out if f(w)]
    return out


def add_filter(f):
    """Register a filter applied by every later words() call."""
    FILTERS.append(f)
