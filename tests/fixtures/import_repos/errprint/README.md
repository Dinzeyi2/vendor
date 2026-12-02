# errprint

```python
from errprint import lookup

try:
    lookup("invalid")
except ValueError as e:
    print(f"Error: {e}")

print(lookup("en"))
```
