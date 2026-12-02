WORDS = {"en": ["a", "the"], "fr": ["le", "la"]}


def lookup(language):
    """Stop words of a language; [] when it is unknown."""
    return WORDS.get(language, [])
