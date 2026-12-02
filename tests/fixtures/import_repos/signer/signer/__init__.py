"""Sign data, then load it back (the data is the caller's; the key is setup)."""
import base64
import hashlib
import json


class Signer:
    def __init__(self, key):
        self.key = key

    def dumps(self, obj):
        raw = json.dumps(obj, sort_keys=True)
        sig = hashlib.sha256((self.key + raw).encode()).hexdigest()[:16]
        return base64.urlsafe_b64encode(raw.encode()).decode() + "." + sig

    def loads(self, token):
        data, sig = token.rsplit(".", 1)
        raw = base64.urlsafe_b64decode(data).decode()
        if hashlib.sha256((self.key + raw).encode()).hexdigest()[:16] != sig:
            raise ValueError("bad signature")
        return json.loads(raw)
