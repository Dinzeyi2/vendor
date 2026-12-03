# statey

```pycon
>>> from statey import words, add_filter
>>> words("en")
['a', 'the', 'of']
```

Filters apply to every later call:

```pycon
>>> add_filter(lambda w: w != "the")
>>> words("en")
['a', 'of']
```
