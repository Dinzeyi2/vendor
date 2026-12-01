# spatial

```python
from spatial import Index

idx = Index()
idx.insert(0, (0.0, 0.0, 1.0, 1.0))
idx.insert(1, (5.0, 5.0, 6.0, 6.0))
list(idx.intersection((0.5, 0.5, 2.0, 2.0)))
>> [0]
```
