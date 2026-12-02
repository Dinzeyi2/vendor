# signer

```python
from signer import Signer

s = Signer("secret key")
token = s.dumps({"id": 5, "name": "signer"})
s.loads(token)
>> {'id': 5, 'name': 'signer'}
```
