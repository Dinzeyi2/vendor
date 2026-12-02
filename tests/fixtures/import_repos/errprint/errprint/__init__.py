WORDS = {"en": ["a", "the"], "fr": ["le", "la"]}


def lookup(language):
    """Stop words of a language."""
    if language not in WORDS:
        raise ValueError(f'Language "{language}" is unavailable.')
    return WORDS[language]
