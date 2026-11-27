"""Restricted pickle loads for persisted server blobs.

Only allows common container / scalar types used by of-ps kv and player fields.
Does not allow arbitrary class instantiation (mitigates RCE if DB is tampered).
"""
from __future__ import annotations

import io
import pickle
from typing import Any

_SAFE_BUILTINS = {
    "builtins": {
        "NoneType": type(None),
        "bool": bool,
        "int": int,
        "float": float,
        "complex": complex,
        "str": str,
        "bytes": bytes,
        "bytearray": bytearray,
        "list": list,
        "tuple": tuple,
        "dict": dict,
        "set": set,
        "frozenset": frozenset,
    },
}


class _RestrictedUnpickler(pickle.Unpickler):
    def find_class(self, module, name):  # noqa: N802 — pickle API
        allowed = _SAFE_BUILTINS.get(module)
        if allowed is not None and name in allowed:
            return allowed[name]
        raise pickle.UnpicklingError(f"refusing to unpickle {module}.{name}")


def loads(data: bytes | bytearray | memoryview) -> Any:
    if not data:
        return None
    return _RestrictedUnpickler(io.BytesIO(data)).load()


def dumps(obj: Any) -> bytes:
    return pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
