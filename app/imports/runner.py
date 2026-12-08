"""Runs INSIDE the sandbox (see sandbox_boot.py), after lockdown, next to untrusted code.

Modes:
- discover: import the package, find its main callable, learn real sample calls from the README
  and docstrings (by running those examples with the candidate functions instrumented), infer an
  input JSON Schema plus converters, and test the function through the same path production uses.
- call:     run one imported operation on JSON inputs (production execution path).
- selftest: report what the sandbox allows (network, secrets, files, identity, limits).

Everything this module returns is treated as untrusted by the caller (validated and size-limited).
"""
from __future__ import annotations

import ast
import dataclasses
import doctest
import enum
import importlib
import inspect
import json
import math
import os
import re
import sys
import types
import typing
from typing import Any, Dict, List, Optional, Tuple

IO_WORDS = {"read", "write", "load", "save", "open", "download", "upload", "fetch", "print", "plot", "show", "main",
            "cli", "serve", "server", "connect", "setup", "install", "configure", "log", "debug", "test", "demo",
            "register", "reset", "set", "get_logger", "run_server", "draw", "display", "render"}
MAX_CALLS_RECORDED = 6
JSON_SCALARS = (str, int, float, bool, type(None))


class InputError(Exception):
    pass


class OutputError(Exception):
    pass


def _exc_text(exc: BaseException, limit: int = 160) -> str:
    """An error from generated code, for the next attempt: an AttributeError on an object also says what
    that object does have, so a method guessed from another version of the library can be corrected."""
    text = f"{type(exc).__name__}: {str(exc)[:limit]}"
    obj = getattr(exc, "obj", None) if isinstance(exc, AttributeError) else None
    if obj is not None:
        try:
            names = [n for n in dir(obj) if not n.startswith("_")][:40]
        except Exception:  # noqa: BLE001 - third-party objects
            names = []
        if names:
            text += f" (a {type(obj).__name__} has: {', '.join(names)})"
    elif isinstance(exc, TypeError):
        sig = _called_signature(exc)
        if sig:
            text += f" (its signature: {sig})"
    return text


ARG_ERROR = re.compile(r"^([A-Za-z_][\w.]*)\(\) (?:got an unexpected keyword|got multiple values|missing \d+ required|"
                       r"takes (?:from )?\d+|takes no )")


def _called_signature(exc: TypeError) -> Optional[str]:
    """The real signature of the function a TypeError says was called wrongly ("Model.add_depot() got an
    unexpected keyword argument 'x'"), looked up in the namespaces of the frames the error went through."""
    m = ARG_ERROR.match(str(exc))
    if not m:
        return None
    first, *rest = m.group(1).split(".")
    tb, frames = exc.__traceback__, []
    while tb is not None:
        frames.append(tb.tb_frame)
        tb = tb.tb_next
    for frame in reversed(frames):
        for space in (frame.f_locals, frame.f_globals):
            obj = space.get(first) if isinstance(space, dict) else None
            if obj is None:
                continue
            try:
                for part in rest:
                    obj = getattr(obj, part)
                return f"{m.group(1)}{inspect.signature(obj)}"[:400]
            except Exception:  # noqa: BLE001 - compiled functions may have no signature
                doc = (getattr(obj, "__doc__", None) or "").strip().splitlines()
                return doc[0][:400] if doc and "(" in doc[0] else None
    return None


# -- JSON conversion ---------------------------------------------------------------------------------
def to_json(value: Any, depth: int = 0) -> Any:
    """JSON for a result. A library object that misbehaves while being converted (a tolist() that
    raises, a property that fails) is "can't be converted", never a crash of the whole run."""
    try:
        return _to_json(value, depth)
    except OutputError:
        raise
    except Exception as exc:  # noqa: BLE001 - third-party objects
        raise OutputError(f"the result is a {type(value).__name__}, which couldn't be converted to JSON "
                          f"({type(exc).__name__}: {str(exc)[:120]})") from None


def _to_json(value: Any, depth: int = 0) -> Any:
    if depth > 20:
        raise OutputError("the result is nested too deeply")
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, enum.Enum):
        return to_json(value.value, depth + 1)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise OutputError(f"the result contains a non-finite number ({value})")
        return value
    if isinstance(value, complex):
        return {"real": value.real, "imag": value.imag}
    mod = type(value).__module__
    if mod.startswith("torch") and hasattr(value, "detach"):
        value, mod = value.detach().cpu().numpy(), "numpy"
    if mod.startswith("numpy"):
        if getattr(value, "ndim", 0) >= 2:
            img = _image_json(value)
            if img is not None:
                return img
        if hasattr(value, "tolist"):
            return to_json(value.tolist(), depth + 1)
    if mod.startswith("PIL") and hasattr(value, "save") and hasattr(value, "size"):
        import base64
        import io
        buf = io.BytesIO()
        value.save(buf, format="PNG")
        return {"image_png_base64": base64.b64encode(buf.getvalue()).decode(), "size": list(value.size),
                "mode": getattr(value, "mode", None)}
    if isinstance(value, dict):
        return {str(to_json(k, depth + 1)): to_json(v, depth + 1) for k, v in value.items()}
    if hasattr(value, "_asdict"):
        return to_json(value._asdict(), depth + 1)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return to_json(dataclasses.asdict(value), depth + 1)
    if isinstance(value, (list, tuple, set, frozenset, range)):
        items = list(value)
        if isinstance(value, (set, frozenset)):
            try:
                items = sorted(items)
            except TypeError:
                pass
        return [to_json(v, depth + 1) for v in items]
    if mod.startswith("decimal") or mod.startswith("fractions"):
        return float(value)
    if mod == "datetime":
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        import base64
        return {"base64": base64.b64encode(bytes(value)).decode()}
    # common library objects: GeoJSON-like geometries, arrays, data frames / series, paths
    if hasattr(value, "__geo_interface__"):
        return to_json(value.__geo_interface__, depth + 1)
    if mod.startswith("pandas") and hasattr(value, "to_dict"):
        try:
            return to_json(value.to_dict(orient="records") if hasattr(value, "columns") else value.tolist(), depth + 1)
        except TypeError:
            return to_json(value.to_dict(), depth + 1)
    if hasattr(value, "tolist") and callable(value.tolist):
        return to_json(value.tolist(), depth + 1)
    if hasattr(value, "isoformat") and callable(value.isoformat):
        return value.isoformat()
    if mod.startswith("pathlib"):
        return str(value)
    fields = _public_fields(value) if not _NO_FIELDS[0] else {}
    if fields:   # a plain library object (a Rating, a Match): its public data, never its repr
        return to_json(fields, depth + 1)
    raise OutputError(f"the result is a {type(value).__name__}, which can't be converted to JSON")


_NO_FIELDS: List[bool] = [False]   # set while asking whether a value is JSON without reading object fields


def _plain_json(value: Any) -> bool:
    """JSON as it is (numbers, text, arrays, tables...), without falling back to a library object's fields."""
    _NO_FIELDS[0] = True
    try:
        to_json(value)
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        _NO_FIELDS[0] = False


FIELDS_SECONDS = 1.0   # describing one library object; more means it's a big structure (a figure), not data


def _public_fields(value: Any) -> Dict[str, Any]:
    """Public read-only properties and public instance attributes of an ordinary object (no methods,
    modules, classes or functions); {} when it has none that convert. A field that is itself a library
    object is left out (never followed into figures, models, trees of objects), and an object that takes
    longer than FIELDS_SECONDS to describe gets {}."""
    import time
    if isinstance(value, (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType,
                          types.MethodType)) or callable(value) and not hasattr(value, "__dict__"):
        return {}
    out: Dict[str, Any] = {}
    cls = type(value)
    t0, before = time.monotonic(), _NO_FIELDS[0]
    _NO_FIELDS[0] = True
    try:
        for name in dir(cls):   # properties first: they are the documented view (Rating.mu, Rating.sigma)
            if name.startswith("_") or len(out) >= 50:
                continue
            if time.monotonic() - t0 > FIELDS_SECONDS:
                return {}
            if isinstance(inspect.getattr_static(cls, name, None), property):
                try:
                    v = getattr(value, name)
                    if not callable(v):
                        out[name] = to_json(v, 18)
                except Exception:  # noqa: BLE001 - a property that fails or doesn't convert
                    continue
        attrs = dict(getattr(value, "__dict__", None) or {})
        for slot in getattr(cls, "__slots__", ()) or ():
            if isinstance(slot, str) and hasattr(value, slot):
                attrs.setdefault(slot, getattr(value, slot))
        for name, v in attrs.items():
            if name.startswith("_") or name in out or callable(v) or len(out) >= 50:
                continue
            if time.monotonic() - t0 > FIELDS_SECONDS:
                return {}
            try:
                out[name] = to_json(v, 18)
            except Exception:  # noqa: BLE001
                continue
    finally:
        _NO_FIELDS[0] = before
    return out


# -- types -> JSON Schema + converters ------------------------------------------------------------------
def _qual(obj) -> str:
    return f"{obj.__module__}:{obj.__qualname__}"


def schema_for_type(tp: Any) -> Tuple[Optional[dict], Optional[str]]:
    """(JSON schema, converter) for a type annotation; (None, None) if unsupported."""
    if tp is inspect.Parameter.empty or tp is typing.Any:
        return None, None
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if tp in (str,):
        return {"type": "string"}, None
    if tp is bool:
        return {"type": "boolean"}, None
    if tp is int:
        return {"type": "integer"}, None
    if tp is float:
        return {"type": "number"}, None
    if tp is type(None):
        return {"type": "null"}, None
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        values = [m.value for m in tp]
        if all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in values):
            return {"enum": values}, "enum:" + _qual(tp)
        return {"enum": [m.name for m in tp]}, "enumname:" + _qual(tp)
    if origin is typing.Literal:
        return {"enum": list(args)}, None
    if origin in (typing.Union, getattr(types, "UnionType", ())):
        subs = [schema_for_type(a) for a in args]
        if any(s is None for s, _ in subs):
            return None, None
        convs = {c for _, c in subs if c}
        return {"anyOf": [s for s, _ in subs]}, (convs.pop() if len(convs) == 1 else None)
    if origin in (list, typing.List, set, frozenset, tuple) or tp in (list, tuple, set):
        conv = {tuple: "tuple", set: "set", frozenset: "set"}.get(origin or tp)
        if origin is tuple and args and args[-1] is not Ellipsis:
            subs = [schema_for_type(a)[0] for a in args]
            if any(s is None for s in subs):
                return None, None
            return {"type": "array", "prefixItems": subs, "minItems": len(args), "maxItems": len(args)}, "tuple"
        item, iconv = schema_for_type(args[0]) if args else ({}, None)
        if item is None:
            return None, None
        if iconv and iconv.startswith("obj:"):   # a list of library objects: each item is built
            conv = iconv
        return {"type": "array", "items": item}, conv
    if origin in (dict, typing.Dict) or tp is dict:
        val = schema_for_type(args[1])[0] if len(args) == 2 else {}
        if val is None:
            return None, None
        return {"type": "object", "additionalProperties": val}, None
    import collections.abc as cabc
    if origin in (cabc.Sequence, cabc.Iterable, cabc.Collection, cabc.MutableSequence):
        item = schema_for_type(args[0])[0] if args else {}
        return ({"type": "array", "items": item}, None) if item is not None else (None, None)
    name = getattr(tp, "__name__", str(tp))
    if name == "ndarray" or "ndarray" in str(tp) or "ArrayLike" in str(tp):
        return {"type": "array"}, "ndarray"
    if _buildable(tp):
        return _object_schema(tp), "obj:" + _qual(tp)
    return None, None


# Library objects as inputs: {"mu": 25, "sigma": 8} -> Rating(mu=25, sigma=8); 25 -> Rating(25); a list of
# those -> a list of objects (any nesting). Only the package's own (or other third-party) classes.
_NOT_BUILDABLE = ("builtins", "typing", "collections", "numpy", "pandas", "datetime", "pathlib", "io", "abc",
                  "enum", "decimal", "fractions", "types", "os", "re")


def _buildable(tp) -> bool:
    if not inspect.isclass(tp) or issubclass(tp, (BaseException, enum.Enum)):
        return False
    mod = (getattr(tp, "__module__", "") or "").split(".")[0]
    if not mod or mod in _NOT_BUILDABLE or mod in sys.stdlib_module_names:
        return False
    try:
        inspect.signature(tp)
    except (TypeError, ValueError):
        return False
    return True


_DESCRIBING: List[type] = []   # classes whose constructor is being described right now (outermost first)
OBJECT_SCHEMA_DEPTH = 3       # library objects inside library objects: described this many levels deep


def _object_schema(cls) -> dict:
    """A JSON shape for building cls: an object of its constructor's arguments (or one positional value).
    A class that refers back to itself, or to a class already being described (vacanza/holidays: a
    country class whose constructor hints name holiday classes that name it again), and anything deeper
    than OBJECT_SCHEMA_DEPTH is left open instead of described forever."""
    if cls in _DESCRIBING or len(_DESCRIBING) >= OBJECT_SCHEMA_DEPTH:
        return {"description": f"a {getattr(cls, '__name__', 'library object')}"}
    _DESCRIBING.append(cls)
    try:
        return _object_schema_of(cls)
    finally:
        _DESCRIBING.pop()


def _object_schema_of(cls) -> dict:
    props = {}
    try:
        params = list(inspect.signature(cls).parameters.values())
    except (TypeError, ValueError):
        params = []
    try:
        hints = typing.get_type_hints(cls.__init__)
    except Exception:  # noqa: BLE001
        hints = {}
    for p in params:
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        s = None
        if p.name in hints:
            s = schema_for_type(hints[p.name])[0]
        if s is None and p.default is not p.empty:
            s = schema_for_value(p.default)[0]
        s = dict(s or {})
        if p.default is not p.empty:
            try:
                s["default"] = to_json(p.default)
            except OutputError:
                pass
        props[p.name] = s
    return {"description": f"a {cls.__name__}: an object of its constructor arguments "
                           f"({', '.join(props) or 'none'}), or a single value",
            "anyOf": [{"type": "object", "properties": props}, {"type": "number"}, {"type": "string"},
                      {"type": "array"}]}


def _build(cls, value: Any) -> Any:
    if isinstance(value, cls):
        return value
    if isinstance(value, list):
        return [_build(cls, v) for v in value]
    if isinstance(value, dict):
        try:
            sig = inspect.signature(cls)
            if not any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values()):
                known = {k: v for k, v in value.items() if k in sig.parameters}
                if value and not known:
                    raise TypeError(f"none of {sorted(value)} is one of its arguments ({', '.join(sig.parameters)})")
                value = known   # extra fields (e.g. computed ones from an earlier result) are ignored
        except (TypeError, ValueError):
            pass
        return cls(**value)
    return cls(value)


def schema_for_value(v: Any) -> Tuple[Optional[dict], Optional[str]]:
    """Schema + converter inferred from an observed example value."""
    if isinstance(v, enum.Enum):
        cls = type(v)
        values = [m.value for m in cls]
        if all(isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in values):
            return {"enum": values}, "enum:" + _qual(cls)
        return {"enum": [m.name for m in cls]}, "enumname:" + _qual(cls)
    if isinstance(v, bool):
        return {"type": "boolean"}, None
    if isinstance(v, int):
        return {"type": "integer"}, None
    if isinstance(v, float):
        return {"type": "number"}, None
    if isinstance(v, str):
        return {"type": "string"}, None
    if v is None:
        return None, None
    if type(v).__module__.startswith("numpy") and hasattr(v, "tolist"):
        return {"type": "array"}, "ndarray"
    if isinstance(v, (list, tuple)):
        conv = "tuple" if isinstance(v, tuple) else None
        if v and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
            s = {"type": "array", "items": {"type": "number"}}
            if isinstance(v, tuple):
                s.update(minItems=len(v), maxItems=len(v))
            return s, conv
        if v and all(isinstance(x, str) for x in v):
            return {"type": "array", "items": {"type": "string"}}, conv
        if v and _leaf_class(v) is not None:
            cls = _leaf_class(v)
            schema = _object_schema(cls)
            for _ in range(_nesting(v)):
                schema = {"type": "array", "items": schema}
            return schema, "obj:" + _qual(cls)
        if v and all(isinstance(x, (list, tuple)) for x in v):
            return {"type": "array", "items": {"type": "array"}}, "tuple" if all(isinstance(x, tuple) for x in v) and conv else conv
        return {"type": "array"}, conv
    if isinstance(v, dict) and all(isinstance(k, str) for k in v):
        return {"type": "object"}, None
    cls = _leaf_class(v)
    if cls is not None:   # a library object, or lists of them (any nesting): built from JSON
        schema = _object_schema(cls)
        for _ in range(_nesting(v)):
            schema = {"type": "array", "items": schema}
        return schema, "obj:" + _qual(cls)
    return None, None


def _leaf_class(v: Any, depth: int = 0):
    """The one buildable class every leaf of v (an object, or nested lists/tuples of them) belongs to."""
    if depth > 4:
        return None
    if isinstance(v, (list, tuple)):
        found = {_leaf_class(x, depth + 1) for x in v}
        return found.pop() if len(found) == 1 else None
    return type(v) if _buildable(type(v)) and not isinstance(v, (str, bytes, int, float, dict)) else None


def _nesting(v: Any) -> int:
    n = 0
    while isinstance(v, (list, tuple)) and v:
        n, v = n + 1, v[0]
    return n


def convert_in(value: Any, conv: Optional[str]) -> Any:
    if conv is None or value is None:
        return value
    if conv in ("file", "pil") or conv.startswith(("fileobj:", "image:")):
        return _file_input(value, conv)
    if conv == "tuple":
        if not isinstance(value, list):
            raise InputError("expected a list")
        return tuple(tuple(x) if isinstance(x, list) else x for x in value) if value and all(
            isinstance(x, list) for x in value) else tuple(value)
    if conv == "set":
        return set(value)
    if conv == "ndarray":
        import numpy
        return numpy.asarray(value)
    if conv.startswith("obj:"):
        mod, _, qual = conv[4:].partition(":")
        cls = importlib.import_module(mod)
        for part in qual.split("."):
            cls = getattr(cls, part)
        try:
            return _build(cls, value)
        except TypeError as exc:
            raise InputError(f"couldn't build a {cls.__name__} from {json.dumps(value)[:80]}: {exc}") from None
    if conv.startswith(("enum:", "enumname:")):
        kind, _, path = conv.partition(":")
        mod, _, qual = path.partition(":")
        cls = importlib.import_module(mod)
        for part in qual.split("."):
            cls = getattr(cls, part)
        try:
            return cls(value) if kind == "enum" else cls[value]
        except (ValueError, KeyError):
            raise InputError(f"must be one of {[m.value if kind == 'enum' else m.name for m in cls]}") from None
    return value


# -- files and images ----------------------------------------------------------------------------------------
FILE_SCHEMA = {"description": "A file: {\"base64\": \"...\", \"filename\": \"name.ext\"}, or an https:// URL",
               "anyOf": [{"type": "object", "properties": {"base64": {"type": "string"},
                                                           "filename": {"type": "string"}}, "required": ["base64"]},
                         {"type": "string"}]}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".gif"}
IMAGE_READERS = {"imread", "read_image", "load_image", "load_img", "decode_image", "imopen"}


def _png(width: int, height: int, channels: int, rows) -> bytes:
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    color = {1: 0, 3: 2, 4: 6}[channels]
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _sample_png(size: int = 256) -> bytes:
    """A test photo stand-in: a colour gradient with a bright disc (edges and depth-like structure)."""
    rows = []
    c = size // 2
    for y in range(size):
        row = bytearray()
        for x in range(size):
            inside = (x - c) ** 2 + (y - c) ** 2 < (size // 4) ** 2
            row += bytes((255, 220, 90) if inside else ((x * 255) // (size - 1), (y * 255) // (size - 1), 128))
        rows.append(row)
    return _png(size, size, 3, rows)


def _scratch_dir() -> str:
    import tempfile
    return tempfile.mkdtemp(prefix="in-", dir=os.environ.get("TMPDIR") or None)


def _materialize(value: Any) -> str:
    """A file input -> a local path: {"base64", "filename"}, a data: URL, or a file the repository ships
    (a relative path inside the repository folder)."""
    import base64
    if isinstance(value, dict) and isinstance(value.get("base64"), str):
        try:
            data = base64.b64decode(value["base64"], validate=False)
        except ValueError:
            raise InputError("the file's base64 couldn't be decoded") from None
        name = re.sub(r"[^\w.-]", "_", os.path.basename(str(value.get("filename") or "input.bin")))[:100] or "input.bin"
    elif isinstance(value, str) and value.startswith("data:") and ";base64," in value:
        mime = value[5:value.index(";")]
        data = base64.b64decode(value.split(",", 1)[1])
        name = "input" + {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif",
                          "image/tiff": ".tif", "text/plain": ".txt", "application/json": ".json"}.get(mime, ".bin")
    elif isinstance(value, str) and value and not os.path.isabs(value) and ".." not in value.replace("\\", "/").split("/") \
            and os.path.isfile(value):
        return value     # a file shipped with the repository
    elif isinstance(value, str) and value.startswith(("http://", "https://")):
        raise InputError("the file at that URL couldn't be downloaded")
    else:
        raise InputError("expected a file: {\"base64\": \"...\", \"filename\": \"name.ext\"} or an https:// URL")
    path = os.path.join(_scratch_dir(), name)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def _read_image(path: str, order: str):
    try:
        import cv2
        img = cv2.imread(path, cv2.IMREAD_COLOR)
        if img is not None:
            return img if order == "bgr" else img[:, :, ::-1].copy()
    except ImportError:
        pass
    try:
        import numpy
        from PIL import Image
        arr = numpy.asarray(Image.open(path).convert("RGB"))
        return arr[:, :, ::-1].copy() if order == "bgr" else arr
    except Exception as exc:  # noqa: BLE001
        raise InputError(f"the image couldn't be decoded: {type(exc).__name__}") from None


def _file_input(value: Any, conv: str) -> Any:
    if conv == "file":
        return _materialize(value)
    if conv.startswith("fileobj:"):
        return open(_materialize(value), conv.split(":", 1)[1], **({} if "b" in conv else {"encoding": "utf-8",  # noqa: SIM115
                                                                                          "errors": "replace"}))
    if conv.startswith("image:"):
        return _read_image(_materialize(value), conv.split(":", 1)[1])
    if conv == "pil":
        from PIL import Image
        return Image.open(_materialize(value))
    raise InputError(f"unknown file converter {conv}")


def _image_json(a) -> Optional[dict]:
    """A picture-shaped array (H x W, or H x W x 1/3/4) -> a PNG (scaled to 0-255) plus its real shape and range."""
    import base64
    try:
        import numpy as np
    except ImportError:
        return None
    if a.dtype.kind not in "biuf" or a.size <= 4096:
        return None
    if not ((a.ndim == 2 and min(a.shape) >= 16) or (a.ndim == 3 and a.shape[2] in (1, 3, 4) and min(a.shape[:2]) >= 16)):
        return None
    f = a.astype("float64")
    finite = np.isfinite(f)
    lo, hi = (float(f[finite].min()), float(f[finite].max())) if finite.any() else (0.0, 0.0)
    u8 = a if a.dtype == np.uint8 else ((np.nan_to_num(f, nan=lo, posinf=hi, neginf=lo) - lo) / ((hi - lo) or 1.0)
                                         * 255).clip(0, 255).astype(np.uint8)
    if u8.ndim == 3 and u8.shape[2] == 1:
        u8 = u8[:, :, 0]
    u8 = np.ascontiguousarray(u8)
    png = _png(u8.shape[1], u8.shape[0], 1 if u8.ndim == 2 else u8.shape[2], (u8[y].tobytes() for y in range(u8.shape[0])))
    return {"image_png_base64": base64.b64encode(png).decode(), "shape": list(a.shape), "dtype": str(a.dtype),
            "min": lo, "max": hi}


# -- documented use cases (README replay) -----------------------------------------------------------------------
READERS = {"imread", "open", "load", "read", "read_image", "load_image", "read_csv", "read_file", "parse", "read_table",
           "read_excel", "read_json", "loadtxt", "genfromtxt", "load_img", "decode_image", "imopen", "read_text",
           "read_bytes", "from_file", "read_parquet", "load_audio", "read_audio", "read_gpx", "parse_file"}
FILE_EXT = re.compile(r"(?i)\.(png|jpe?g|bmp|tiff?|webp|gif|gpx|kml|geojson|json|csv|tsv|txt|xml|shp|nc|h5|wav|mp3|"
                      r"flac|pdf|las|laz|ply|obj|stl|npy|npz|parquet|xlsx?|svg|mp4|fasta|fa|fastq|pdb)$")
WRAPPERS = {"list", "tuple", "dict", "set", "sorted", "str", "repr", "len", "round", "float", "int", "sum", "min", "max",
            "print", "next", "iter", "abs", "bool", "frozenset", "reversed", "enumerate", "display", "pprint"}
# where repositories keep example inputs, best first (assets/ and docs/ are mostly README figures)
SAMPLE_DIRS = ("examples", "example", "samples", "sample", "demo", "demos", "test_data", "testdata", "test_files",
               "data", "fixtures", "tests", "test", "images", "imgs", "inputs", "input", "assets", "asset", "docs")
FIGURE_NAMES = re.compile(r"(?i)teaser|banner|logo|header|overview|pipeline|architecture|arch|framework|figure|fig\d|"
                          r"badge|screenshot|comparison|results?_|demo\.gif")
MAX_PARAMS, MAX_PROGRAM = 30, 100_000
_REPO_FILES: Optional[List[str]] = None


def _repo_files() -> List[str]:
    global _REPO_FILES
    if _REPO_FILES is None:
        found = []
        for dirpath, dirnames, filenames in os.walk("."):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("node_modules", "site", "__pycache__")]
            for f in filenames:
                found.append(os.path.join(dirpath, f)[2:])
                if len(found) >= 20000:
                    break
        _REPO_FILES = found
    return _REPO_FILES


def _sample_file(path: str, reader: str) -> Optional[str]:
    """A stand-in for a file a README example opens that doesn't exist ('your/image/path', 'test.gpx'):
    a file of the same kind the repository ships, else (for images) a generated test picture."""
    if not path or len(path) > 300 or path.startswith(("http://", "https://")) or os.path.exists(path):
        return None
    ext = os.path.splitext(path)[1].lower()
    imagey = ext in IMAGE_EXT or reader in IMAGE_READERS or bool(re.search(r"(?i)image|img|photo|picture", path))
    if not ext and not imagey:
        return None
    wanted = {ext} if ext else IMAGE_EXT

    def rank(f: str):
        parts = [p.lower() for p in f.replace("\\", "/").split("/")[:-1]]
        where = min((SAMPLE_DIRS.index(p) for p in parts if p in SAMPLE_DIRS), default=len(SAMPLE_DIRS))
        try:
            size = os.path.getsize(f)
        except OSError:
            size = 1 << 40
        # an example input from an examples/samples folder, not a README figure; modest files first
        return (bool(FIGURE_NAMES.search(os.path.basename(f))), where, size > 2 * 1024 * 1024, size, f)
    hits = sorted((f for f in _repo_files() if os.path.splitext(f)[1].lower() in wanted), key=rank)
    for f in hits:
        try:
            if 0 < os.path.getsize(f) <= 20 * 1024 * 1024:
                return f
        except OSError:
            continue
    if imagey:
        target = os.path.join(_scratch_dir(), "example" + (ext if ext in (".png",) else ".png"))
        with open(target, "wb") as fh:
            fh.write(_sample_png())
        return target
    return None


def _callee(func) -> str:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


_VARIANTS: Optional[Dict[str, str]] = None


def _variants() -> Dict[str, str]:
    """{variant token: smallest downloaded variant}, computed by the trusted weights step (it knows
    every linked weight file, including the ones too large to download)."""
    global _VARIANTS
    if _VARIANTS is None:
        try:
            raw = json.loads(os.environ.get("COGNEX_WEIGHT_VARIANTS") or "{}")
            _VARIANTS = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        except ValueError:
            _VARIANTS = {}
    return _VARIANTS


def _smaller(node):
    """A string literal naming a larger model variant -> the smallest downloaded one (discovery checks
    the example with the variant that fits the worker; callers can still pass the larger name)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in _variants():
        return ast.copy_location(ast.Constant(_variants()[node.value]), node)
    return node


class _Placeholders(ast.NodeTransformer):
    def visit_Assign(self, node):
        self.generic_visit(node)
        node.value = _smaller(node.value)
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        node.args = [_smaller(a) for a in node.args]
        for kw in node.keywords:
            kw.value = _smaller(kw.value)
        name = _callee(node.func)
        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            v = node.args[0].value
            if name in READERS or FILE_EXT.search(v):
                new = _sample_file(v, name)
                if new:
                    node.args[0] = ast.copy_location(ast.Constant(new), node.args[0])
        return node


def _pure_chain(node) -> bool:
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name)


def _owner_module(obj) -> str:
    try:
        obj = inspect.unwrap(obj)
    except (ValueError, TypeError):
        pass
    if inspect.ismodule(obj):
        return obj.__name__
    self_ = getattr(obj, "__self__", None)
    if self_ is not None and not inspect.ismodule(self_):
        return getattr(type(self_) if not inspect.isclass(self_) else self_, "__module__", "") or ""
    return getattr(obj, "__module__", None) or getattr(type(obj), "__module__", "") or ""


def _main_call(expr):
    """The call that does the work: f(...), or the one inside list(...) / print(...) / round(...)."""
    node = expr
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in WRAPPERS and node.args:
        node = node.args[0]
    return node if isinstance(node, ast.Call) else None


def _related(call, ns: dict, pkg: str) -> bool:
    if call is None:
        return False
    for sub in ast.walk(call.func):
        if isinstance(sub, (ast.Name, ast.Attribute)) and _pure_chain(sub):
            try:
                obj = eval(compile(ast.Expression(sub), "<chain>", "eval"), ns)  # noqa: S307 - names only, no calls
            except BaseException:  # noqa: BLE001
                continue
            if _owner_module(obj).split(".")[0] == pkg:
                return True
    return False


def _value_node(tree):
    """(expression whose value is the result, assigned name or None) for a one-statement unit."""
    if len(tree.body) != 1:
        return None, None
    st = tree.body[0]
    if isinstance(st, ast.Expr):
        v = st.value
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in ("print", "display", "pprint") \
                and v.args and not v.keywords:
            return (v.args[0] if len(v.args) == 1 else ast.Tuple(elts=list(v.args), ctx=ast.Load())), None
        return v, None
    if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
        return st.value, st.targets[0].id
    return None, None


def _progress(text: str) -> None:
    """What the run is doing now, in <scratch>/.progress: a run the kernel kills still says where."""
    scratch = os.environ.get("COGNEX_SCRATCH")
    if scratch:
        try:
            with open(os.path.join(scratch, ".progress"), "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            pass


def _doc_snippets(docs: List[dict]) -> List[Tuple[str, Optional[str], int]]:
    """Examples outside the README: code blocks of docs pages, example scripts, notebook cells."""
    out: List[Tuple[str, Optional[str], int]] = []
    for k, d in enumerate(docs[:25]):
        text, kind = str(d.get("text") or ""), d.get("kind")
        if kind == "notebook":
            blocks = [c for c in (d.get("cells") or []) if isinstance(c, str)]
        elif kind == "script":
            blocks = [text]
        else:
            blocks = _code_blocks(text)
        for j, block in enumerate(blocks[:40]):
            lines = [l for l in block.splitlines() if not l.lstrip().startswith(("%", "!"))]   # notebook magics
            out += [(src, exp, 500 + k * 50 + j) for src, exp in _statements("\n".join(lines))]
            if len(out) > 400:
                return out
    return out


EXAMPLE_SECONDS = 90          # each documented example (and each replay) gets its own budget
DATA_MAX_ITEMS = 20_000       # README data passed into the call (a signal, a table) becomes an input up to this size
SAMPLE_ITEMS = 256            # when the documented result is too large to publish, the sample data is cut to this
_DEADLINE: List[float] = []   # discovery's overall deadline (monotonic seconds), when the payload gives one
_STARTED = __import__("time").monotonic()   # the budget counts from process start (importing the package too)


def _seed() -> None:
    """The same random numbers every time: README examples often make random test data."""
    import random
    random.seed(0)
    np = sys.modules.get("numpy")
    if np is not None:
        try:
            np.random.seed(0)
        except Exception:  # noqa: BLE001
            pass
    torch = sys.modules.get("torch")
    if torch is not None:
        try:
            torch.manual_seed(0)
        except Exception:  # noqa: BLE001
            pass


class _Budget:
    """Wall-clock budget for one example: SIGALRM raises TimeoutError in it (Linux; elsewhere no limit)."""

    def __init__(self, seconds: float):
        import time
        if _DEADLINE:
            seconds = min(seconds, _DEADLINE[0] - time.monotonic())
        self.seconds = max(1.0, seconds)
        self.armed = False

    def __enter__(self):
        import signal
        import threading
        if hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread():
            def _raise(signum, frame):
                raise TimeoutError(f"took longer than its {self.seconds:.0f}s budget")
            self.old = signal.signal(signal.SIGALRM, _raise)
            signal.setitimer(signal.ITIMER_REAL, self.seconds)
            self.armed = True
        return self

    def __exit__(self, *exc):
        if self.armed:
            import signal
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self.old)
        return False


def _out_of_time() -> bool:
    import time
    return bool(_DEADLINE) and time.monotonic() > _DEADLINE[0] - 5


def _unwrap_main(snippets):
    """`if __name__ == "__main__":` blocks (common in examples that use multiprocessing): their body is
    the example."""
    out = []
    for src, expect, block in snippets:
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError, RecursionError):
            out.append((src, expect, block))
            continue
        st = tree.body[0] if len(tree.body) == 1 else None
        if isinstance(st, ast.If) and isinstance(st.test, ast.Compare) and isinstance(st.test.left, ast.Name) \
                and st.test.left.id == "__name__" and not st.orelse:
            out += [(ast.unparse(b), None, block) for b in st.body]
        else:
            out.append((src, expect, block))
    return out


def _run_units(snippets, ns: dict, rec: "Recorder", pkg: str, start: int = 0) -> List[dict]:
    """Run the documented examples in order (shared namespace, like a reader would), recording each
    statement: did it run, what it returned, does it call the package."""
    units = []
    for i, (src, expect, block) in enumerate(snippets[:200], start):
        unit = {"i": i, "block": block, "expect": expect, "ok": False, "value": None, "tree": None, "related": False}
        units.append(unit)
        try:
            tree = ast.fix_missing_locations(_Placeholders().visit(ast.parse(src)))
        except (SyntaxError, ValueError, RecursionError):
            continue
        unit["tree"] = tree
        if _out_of_time():
            unit["error"] = "not run: discovery's time ran out"
            continue
        _progress(f"running documented example {i + 1}: {src.strip().splitlines()[0][:150]}")
        rec.current_expect = expect
        _seed()
        import contextlib
        import io
        buf = io.StringIO()
        try:
            expr, target = _value_node(tree)
            with contextlib.redirect_stdout(buf), _Budget(EXAMPLE_SECONDS):
                if expr is not None and target is None:
                    unit["value"] = eval(compile(ast.fix_missing_locations(ast.Expression(expr)), "<example>", "eval"), ns)  # noqa: S307
                else:
                    exec(compile(tree, "<example>", "exec"), ns)  # noqa: S102 - untrusted README code, in the sandbox
                    unit["value"] = ns.get(target) if target else None
            unit["ok"] = True
            if unit["value"] is None and buf.getvalue().strip():   # it prints its result (doctests, loops, with)
                unit["value"], unit["printed"] = _printed(buf.getvalue()), True
            unit["related"] = (_related(_main_call(expr), ns, pkg) if expr is not None else False) or \
                (unit["value"] is not None and _owner_module(unit["value"]).split(".")[0] == pkg) or \
                (unit.get("printed", False) and _mentions(tree, ns, pkg))
            call = _main_call(expr) if expr is not None else None
            unit["label"] = _callee(call.func) if call is not None else (target or _first_call(tree, ns, pkg) or "run")
            unit["callee"] = call
        except BaseException as exc:  # noqa: BLE001
            unit["error"] = _exc_text(exc, 200)
        finally:
            rec.current_expect = None
    return units


def _printed(text: str) -> Any:
    lines = [l.rstrip() for l in text.strip("\n").splitlines()]
    return lines[0] if len(lines) == 1 else lines


def _mentions(tree, ns: dict, pkg: str) -> bool:
    """Does this statement use the package (its module, functions, or objects it made)?"""
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and n.id in ns:
            if _owner_module(ns[n.id]).split(".")[0] == pkg:
                return True
    return False


def _first_call(tree, ns: dict, pkg: str) -> Optional[str]:
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and _pure_chain(n.func) and _related(n, ns, pkg):
            return _callee(n.func)
    return None


def _names(tree, kind) -> set:
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, kind):
            out.add(n.id)
        elif kind is ast.Store and isinstance(n, (ast.Import, ast.ImportFrom)):
            out |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif kind is ast.Store and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
    return out


def _mutated(tree, ns: Optional[dict] = None) -> set:
    """Objects a statement changes in place: `idx.insert(...)`, `model.load_state_dict(...)`. Calling a
    module's function (`humanize.intcomma(5)`) or a class's changes nothing."""
    out = set()

    def root(node):
        while isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        if isinstance(node, ast.Name):
            obj = (ns or {}).get(node.id)
            if not (inspect.ismodule(obj) or inspect.isclass(obj)):
                out.add(node.id)
    for st in tree.body:
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Attribute):
            root(st.value.func)
        # kf.F = ..., kf.R *= 4, cfg["k"] = v: configuring an object in place
        targets = st.targets if isinstance(st, ast.Assign) else [st.target] if isinstance(st, (ast.AugAssign, ast.AnnAssign)) else []
        for tgt in targets:
            for el in (tgt.elts if isinstance(tgt, (ast.Tuple, ast.List)) else [tgt]):
                if isinstance(el, (ast.Attribute, ast.Subscript)):
                    root(el)
    return out


def _bound_here(tree) -> set:
    """Names a statement binds before using them (with ... as x, for x in, comprehension and except
    targets, imports, def/class and their parameters): no earlier definition of these is needed."""
    out = set()

    def targets(node):
        for n in ast.walk(node):
            if isinstance(n, ast.Name):
                out.add(n.id)
    for n in ast.walk(tree):
        if isinstance(n, ast.withitem) and n.optional_vars is not None:
            targets(n.optional_vars)
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
            targets(n.target)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            out.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
    return out


def _slice(units: List[dict], t: int, ns: Optional[dict] = None, given: frozenset = frozenset()) -> List[int]:
    """The statements the use case at `t` depends on (its inputs, the objects it uses and what set them up).
    `given` names are supplied as inputs, so what made them in the README isn't replayed."""
    needed = _names(units[t]["tree"], ast.Load) - _bound_here(units[t]["tree"]) - set(given)
    keep = [t]
    for j in range(t - 1, -1, -1):
        u = units[j]
        if not u["ok"] or u["tree"] is None:
            continue
        if _names(u["tree"], ast.Store) & needed or _mutated(u["tree"], ns) & needed:
            keep.append(j)
            needed |= _names(u["tree"], ast.Load) - _bound_here(u["tree"]) - set(given)
    return sorted(keep)


FOLD_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod)


def _folded(node) -> Optional[float]:
    """Arithmetic on number constants (asa=20 / 60): its value, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _folded(node.operand)
        return None if v is None else (-v if isinstance(node.op, ast.USub) else v)
    if isinstance(node, ast.BinOp) and isinstance(node.op, FOLD_OPS):
        a, b = _folded(node.left), _folded(node.right)
        if a is None or b is None:
            return None
        ops = {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.Mult: lambda: a * b, ast.Div: lambda: a / b,
               ast.FloorDiv: lambda: a // b, ast.Mod: lambda: a % b}
        try:
            return ops[type(node.op)]()
        except (ZeroDivisionError, OverflowError):
            return None
    return None


def _literal(node, fold: bool = False) -> Tuple[bool, Any]:
    if fold and isinstance(node, ast.BinOp):
        v = _folded(node)
        return (True, v) if v is not None else (False, None)
    if isinstance(node, (ast.Constant, ast.Tuple, ast.List, ast.Dict, ast.UnaryOp)):
        try:
            v = ast.literal_eval(node)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            return False, None
        try:
            if v is None or isinstance(v, (bytes, complex, set, frozenset)):
                return False, None
            json.dumps(v)
            return True, v
        except (TypeError, ValueError):
            return False, None
    return False, None


class _Params(ast.NodeTransformer):
    """Turn the use case's literal values into named inputs (with the README's values as defaults)."""

    def __init__(self, ns: dict, pkg: str, rename: Optional[Dict[str, str]] = None,
                 defaulted: frozenset = frozenset()):
        self.ns, self.pkg, self.params, self.rename = ns, pkg, {}, rename or {}
        self.in_target = False   # literals of the documented call itself are its required inputs
        self.setup_data = False  # a setup step that builds the object the call uses (G.add_edges_from([...]))
        self.overridable = False  # a step building the object the call runs on (queue = ErlangC(transactions=100))
        self.defaulted = defaulted   # the call's parameters that have a default: values for them are settings
        self.sole = False            # the call takes exactly one parameter

    def _name(self, base: str) -> str:
        base = re.sub(r"\W", "_", base).strip("_") or "value"
        if not base[0].isalpha():
            base = "v_" + base
        name, n = base[:60], 2
        while name in self.params:
            name, n = f"{base[:56]}_{n}", n + 1
        return name

    def _sub(self, name: str, node) -> ast.AST:
        return ast.copy_location(ast.Subscript(value=ast.Name("__cognex_in__", ast.Load()), slice=ast.Constant(name),
                                               ctx=ast.Load()), node)

    def _add(self, base: str, value: Any, node, file: bool = False, imagey: bool = False):
        named = base in self.rename.values()
        setup = not (self.in_target or file or named) and self.setup_data and _dataset(value)
        setup = setup or not (self.in_target or file or named) and self.overridable   # optional, example's value
        if len(self.params) >= MAX_PARAMS or not (self.in_target or file or named or setup):
            return node   # setup constants stay as documented
        name = self._name(base)
        setting = not file and not setup and base in self.defaulted   # alpha=0.85: optional, documented default
        if setting and self.defaulted == {base} and self.sole and isinstance(value, (int, float))                 and not isinstance(value, bool):
            setting = False   # env.run(until=2): the call's only parameter, a number that controls the run
        self.params[name] = {"value": value, "file": file, "image": imagey, "setting": setting,
                             "required": (self.in_target or file or named) and not setting}
        return self._sub(name, node)

    def visit_Assign(self, node):
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and not node.targets[0].id.startswith("_"):
            ok, v = _literal(node.value, fold=self.overridable)
            if ok:
                tid = node.targets[0].id
                node.value = self._add(self.rename.get(tid, tid), v, node.value)
                return node
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple) and isinstance(node.value, ast.Tuple) \
                and len(node.targets[0].elts) == len(node.value.elts) and all(isinstance(e, ast.Name) for e in node.targets[0].elts):
            elts = []
            for tgt, val in zip(node.targets[0].elts, node.value.elts):
                ok, v = _literal(val)
                elts.append(self._add(self.rename.get(tgt.id, tgt.id), v, val) if ok else val)
            node.value.elts = elts
            return node
        self.generic_visit(node)
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        name = _callee(node.func)
        target = None
        if _pure_chain(node.func):
            try:
                target = eval(compile(ast.Expression(node.func), "<chain>", "eval"), self.ns)  # noqa: S307
            except BaseException:  # noqa: BLE001
                target = None
        ours = target is not None and _owner_module(target).split(".")[0] == self.pkg
        if not ours and name not in READERS:
            return node
        labels = {}
        if target is not None:
            try:
                bound = inspect.signature(target).bind_partial(*range(len(node.args)))
                labels = {v: k for k, v in bound.arguments.items() if isinstance(v, int)}
            except (TypeError, ValueError):
                labels = {}
        for i, a in enumerate(list(node.args)):
            ok, v = _literal(a, fold=self.overridable and ours)
            if not ok:
                continue
            file = name in READERS and isinstance(v, str) and (os.path.exists(v) or bool(FILE_EXT.search(v)))
            if not ours and not file:
                continue
            imagey = file and (name in IMAGE_READERS or os.path.splitext(v)[1].lower() in IMAGE_EXT)
            base = ("image" if imagey else "file") if file else labels.get(i) or f"{name}_{i + 1}"
            node.args[i] = self._add(base, v, a, file=file, imagey=imagey)
        if ours:
            for kw in node.keywords:
                ok, v = _literal(kw.value, fold=self.overridable) if kw.arg else (False, None)
                if ok:
                    kw.value = self._add(kw.arg, v, kw.value)
        return node


def _data_like(value: Any) -> bool:
    """A collection (an edge list, a table, a series): data a caller would replace, not a constant."""
    np = sys.modules.get("numpy")
    if np is not None and isinstance(value, np.ndarray):
        return value.size >= 2
    return isinstance(value, (list, tuple, dict)) and len(value) >= 2


def _fills_object(tree) -> bool:
    """obj.method(...) as a statement of its own: it fills in an object (G.add_edges_from([...]))."""
    st = tree.body[0] if len(tree.body) == 1 else None
    return isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Attribute)         and isinstance(st.value.func.value, ast.Name)


def _dataset(value: Any) -> bool:
    """Data a setup step loads into an object: a list of values or a collection of records, not a single
    record such as a bounding box tuple (idx.insert(0, (0, 0, 1, 1)) stays as documented)."""
    np = sys.modules.get("numpy")
    if np is not None and isinstance(value, np.ndarray):
        return value.size >= 2
    if isinstance(value, dict):
        return len(value) >= 2
    if isinstance(value, list):
        return len(value) >= 2
    return isinstance(value, tuple) and len(value) >= 2 and all(isinstance(v, (list, tuple, dict)) for v in value)


def _sole_parameter(unit: dict, ns: dict) -> bool:
    """The documented call's function takes exactly one parameter (self, *args and **kwargs aside)."""
    call = unit.get("callee")
    if call is None or not _pure_chain(call.func):
        return False
    try:
        target = eval(compile(ast.Expression(call.func), "<chain>", "eval"), ns)  # noqa: S307 - names only
        params = [p for p in inspect.signature(target).parameters.values()
                  if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    except BaseException:  # noqa: BLE001
        return False
    return len(params) == 1


def _defaulted(unit: dict, ns: dict) -> frozenset:
    """Parameters of the documented call that have a default value (alpha, max_iter): its settings."""
    call = unit.get("callee")
    if call is None or not _pure_chain(call.func):
        return frozenset()
    try:
        target = eval(compile(ast.Expression(call.func), "<chain>", "eval"), ns)  # noqa: S307 - names only
        return frozenset(p.name for p in inspect.signature(target).parameters.values() if p.default is not p.empty)
    except BaseException:  # noqa: BLE001
        return frozenset()


def _arg_names(unit: dict, ns: dict) -> Dict[str, str]:
    """README variables passed straight into the use case's call -> the call's own parameter names
    (geodist(lyon, paris) -> point1, point2)."""
    call = unit.get("callee")
    if call is None or not _pure_chain(call.func):
        return {}
    try:
        target = eval(compile(ast.Expression(call.func), "<chain>", "eval"), ns)  # noqa: S307 - names only
        bound = inspect.signature(target).bind_partial(*range(len(call.args)))
    except BaseException:  # noqa: BLE001
        return {}
    out = {}
    for name, i in bound.arguments.items():
        if isinstance(i, int) and isinstance(call.args[i], ast.Name):
            out[call.args[i].id] = name
    for kw in call.keywords:
        if kw.arg and isinstance(kw.value, ast.Name):
            out[kw.value.id] = kw.arg
    return out if len(set(out.values())) == len(out) else {}


def _extra_params(unit: dict, ns: dict, taken: set) -> List[dict]:
    call = unit.get("callee")
    if call is None or not _pure_chain(call.func) or any(k.arg is None for k in call.keywords) or             any(isinstance(a, ast.Starred) for a in call.args):
        return []
    try:
        target = inspect.unwrap(eval(compile(ast.Expression(call.func), "<chain>", "eval"), ns))  # noqa: S307
        sig = inspect.signature(target)
        bound = sig.bind_partial(*range(len(call.args)), **{k.arg: 0 for k in call.keywords})
        try:
            hints = typing.get_type_hints(target)
        except Exception:  # noqa: BLE001
            hints = {}
    except BaseException:  # noqa: BLE001
        return []
    out = []
    for p in sig.parameters.values():
        if p.name in bound.arguments or p.default is p.empty or p.name in taken or                 p.kind in (p.POSITIONAL_ONLY, p.VAR_POSITIONAL, p.VAR_KEYWORD) or p.name.startswith("_"):
            continue
        schema, conv = schema_for_type(hints[p.name]) if p.name in hints else (None, None)
        if schema is None:
            schema, conv = schema_for_value(p.default)
        if schema is None or (conv or "").startswith("obj:"):   # settings only, not library objects
            continue
        try:
            schema = {**schema, "default": to_json(p.default)}
        except OutputError:
            pass
        out.append({"name": p.name, "schema": schema, "convert": conv, "required": False, "extra": True})
    return out[:MAX_PARAMS]


def _imports_for(program: str, ns: dict) -> str:
    """Imports for every name the replayed example uses but doesn't define (doctests rely on names
    already in scope; a fresh call process has none of them): from where each lived at discovery."""
    import builtins
    try:
        tree = ast.parse(program)
    except SyntaxError:
        return ""
    free = _names(tree, ast.Load) - _names(tree, ast.Store) - set(dir(builtins)) - {
        "__cognex_in__", "__cognex_extra__", "__cognex_printed__", "__cognex_seed__"}
    out = []
    for name in sorted(free):
        obj = ns.get(name)
        if obj is None:
            continue
        try:
            obj = inspect.unwrap(obj)
        except (ValueError, TypeError):
            pass
        if inspect.ismodule(obj):
            out.append(f"import {obj.__name__} as {name}" if obj.__name__ != name else f"import {name}")
            continue
        mod, qual = getattr(obj, "__module__", None), getattr(obj, "__qualname__", None)
        if isinstance(mod, str) and isinstance(qual, str) and "." not in qual and "<" not in qual:
            try:
                if inspect.unwrap(getattr(importlib.import_module(mod), qual)) is obj:
                    out.append(f"from {mod} import {qual}" + (f" as {name}" if qual != name else ""))
            except (ImportError, AttributeError, ValueError, TypeError):
                pass
    return "\n".join(out)


def _flow_names(call) -> set:
    """Names a call is given (its arguments) and the object it is called on (algo in algo.predict())."""
    names = {a.id for a in list(call.args) + [k.value for k in call.keywords] if isinstance(a, ast.Name)}
    base = call.func
    while isinstance(base, (ast.Attribute, ast.Call)):
        base = base.value if isinstance(base, ast.Attribute) else base.func
    if isinstance(base, ast.Name):
        names.add(base.id)
    return names


def _is_data(value: Any) -> bool:
    """README data a caller would send: numeric arrays and (nested) lists of numbers, not too large."""
    np = sys.modules.get("numpy")
    if np is not None and isinstance(value, np.ndarray):
        return value.dtype.kind in "biuf" and 0 < value.size <= DATA_MAX_ITEMS and value.ndim <= 2
    if isinstance(value, (list, tuple)) and value:
        flat = [x for row in value for x in (row if isinstance(row, (list, tuple)) else [row])]
        return len(flat) <= DATA_MAX_ITEMS and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                                   for x in flat)
    return False


def _data_inputs(units: List[dict], t: int, ns: dict) -> Dict[str, Any]:
    """Variables holding data that reach the documented call through its arguments or the object it is
    called on (fit -> predict chains), made by code rather than written as literals or read from files."""
    call = units[t].get("callee")
    if call is None:
        return {}
    pending, out, seen = set(_flow_names(call)), {}, set()
    for j in range(t - 1, -1, -1):
        u = units[j]
        if not pending or not u["ok"] or u["tree"] is None:
            continue
        made = _names(u["tree"], ast.Store) & pending
        if not made:
            continue
        pending -= made
        for name in made:
            if name in seen:
                continue
            seen.add(name)
            st = u["tree"].body[0] if len(u["tree"].body) == 1 else None
            literal = isinstance(st, ast.Assign) and _literal(st.value)[0]
            reads = any(isinstance(n, ast.Call) and _callee(n.func) in READERS for n in ast.walk(u["tree"]))
            if not literal and not reads and _is_data(ns.get(name)):
                out[name] = ns[name]
            elif not literal:   # an object built from data (algo = Pelt().fit(signal)): follow what it is given
                for n in ast.walk(u["tree"]):
                    if isinstance(n, ast.Call):
                        pending |= _flow_names(n) - {name}
    return out


def _fed_by(units: List[dict], t: int, keep: List[int]) -> set:
    """The setup statements that produce the values the documented call is given (token in
    s.loads(token)): what they're made from is the caller's data, not a constant."""
    call = units[t].get("callee")
    if call is None:
        return set()
    names = {a.id for a in list(call.args) + [k.value for k in call.keywords] if isinstance(a, ast.Name)}
    out = set()
    for j in sorted((k for k in keep if k < t), reverse=True):
        made = _names(units[j]["tree"], ast.Store) & names
        if made and not isinstance(units[j]["tree"].body[0], (ast.Import, ast.ImportFrom)):
            out.add(j)
            names -= made
    return out


def _builds_receiver(units: List[dict], t: int, keep: List[int]) -> set:
    """The setup statements that build or fill the object the documented call runs on, and what they are
    made from: queue = ErlangC(transactions=100, aht=3) for queue.required_positions(...); sf =
    StatsForecast(...), sf.fit(df), df = ..., counts = [...] for sf.predict(...). Imports never count."""
    call = units[t].get("callee")
    if call is None:
        return set()
    base = call.func
    while isinstance(base, (ast.Attribute, ast.Call)):
        base = base.value if isinstance(base, ast.Attribute) else base.func
    if not isinstance(base, ast.Name) or base is call.func:
        return set()   # a plain function call: nothing is built for it to run on
    names, out = {base.id}, set()
    for j in sorted((k for k in keep if k < t), reverse=True):
        tree = units[j]["tree"]
        if tree is None or not tree.body or isinstance(tree.body[0], (ast.Import, ast.ImportFrom)):
            continue
        st = tree.body[0]
        fills = isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Attribute)             and isinstance(st.value.func.value, ast.Name) and st.value.func.value.id in names   # sf.fit(df)
        if _names(tree, ast.Store) & names or fills:
            out.add(j)
            names |= _names(tree, ast.Load) - _bound_here(tree)
    return out


def _use_case(units: List[dict], t: int, ns: dict, pkg: str) -> dict:
    """The workflow (spec) that replays use case `t` with its literal values as inputs."""
    import copy
    data = _data_inputs(units, t, ns)
    keep = _slice(units, t, ns, frozenset(data))
    rename = _arg_names(units[t], ns)
    tr = _Params(ns, pkg, rename, _defaulted(units[t], ns))
    generated = units[t].get("block", 0) >= 3000   # a generated example (synthesized for this import)
    tr.sole = _sole_parameter(units[t], ns)
    extras: List[dict] = []
    trees = {j: copy.deepcopy(units[j]["tree"]) for j in keep}
    done: Dict[int, str] = {}
    feeds = _fed_by(units, t, keep)
    builds = _builds_receiver(units, t, keep) if generated else set()
    for j in [t] + [k for k in keep if k != t]:   # the documented call names its inputs first
        tree = trees[j]
        tr.in_target = j == t or j in feeds
        # generated examples only: README/docs discovery stays as it was (their setup lists stay constants)
        tr.setup_data = generated and j != t and j not in feeds and _fills_object(tree)
        # generated examples: the values that build the object the call runs on can be changed by the caller
        tr.overridable = j in builds and j != t and j not in feeds
        if j == t and units[t].get("printed"):
            import textwrap
            body = ast.unparse(ast.fix_missing_locations(tr.visit(tree)))
            done[j] = ("import contextlib as __cognex_ctx__, io as __cognex_io__\n"
                       "__cognex_buf__ = __cognex_io__.StringIO()\n"
                       "with __cognex_ctx__.redirect_stdout(__cognex_buf__):\n" + textwrap.indent(body, "    ") +
                       "\n__cognex_result__ = __cognex_printed__(__cognex_buf__.getvalue())")
            continue
        if j == t:
            expr, target = _value_node(tree)
            if target is None and expr is not None:
                tree = ast.Module(body=[ast.Assign(targets=[ast.Name("__cognex_result__", ast.Store())], value=expr)],
                                  type_ignores=[])
            tree = tr.visit(tree)
            extras = _extra_params(units[t], ns, set(tr.params))
            call = _main_call(tree.body[0].value) if extras and isinstance(tree.body[0], ast.Assign) else None
            if call is not None:   # the call's other parameters, passed only when the caller sets them
                call.keywords.append(ast.keyword(arg=None, value=ast.Name("__cognex_extra__", ast.Load())))
            else:
                extras = []
            done[j] = ast.unparse(ast.fix_missing_locations(tree)) + \
                (f"\n__cognex_result__ = {target}" if target is not None else "")
        else:
            done[j] = ast.unparse(ast.fix_missing_locations(tr.visit(tree)))
    lines = ["__cognex_seed__()\n" + done[j] for j in keep]   # the same random numbers as the README run
    data_params = []
    for name, value in data.items():
        api = rename.get(name, name)
        if api in tr.params or not re.fullmatch(r"[A-Za-z_]\w{0,59}", api):
            api = tr._name(api)
        np = sys.modules.get("numpy")
        is_array = np is not None and isinstance(value, np.ndarray)
        schema = {"type": "array", "description": "data" + (f" (shape {list(value.shape)} in the documented example)"
                                                           if is_array else "")}
        lines.insert(0, f"{name} = __cognex_in__[{api!r}]")
        data_params.append({"name": api, "schema": schema, "convert": "ndarray" if is_array else None,
                            "required": True, "default": to_json(value), "data": True})
    preamble = _imports_for("\n".join(lines), ns)
    if preamble:
        lines.insert(0, preamble)
    params = data_params + list(extras)
    for name, p in tr.params.items():
        v = p["value"]
        if p["file"]:
            default: Any = v
            if os.path.isabs(v) and os.path.isfile(v) and os.path.getsize(v) <= 2 * 1024 * 1024 and \
                    not os.path.abspath(v).startswith(os.getcwd()):
                import base64
                with open(v, "rb") as fh:
                    default = {"base64": base64.b64encode(fh.read()).decode(), "filename": os.path.basename(v)}
            elif os.path.isabs(v):
                default = os.path.relpath(v)
            params.append({"name": name, "schema": {**FILE_SCHEMA, "description": FILE_SCHEMA["description"]
                                                    + (" (an image)" if p["image"] else "")},
                           "convert": "file", "required": True, "default": default, "file": True})
            continue
        schema, conv = schema_for_value(v)
        if schema is None:
            schema = {}
        dv = v if not isinstance(v, tuple) else list(v)
        params.append({"name": name, "schema": schema if p["required"] else {**schema, "default": dv},
                       "convert": conv, "required": p["required"], "default": dv,
                       **({"setting": True} if p.get("setting") else {})})
    return {"kind": "workflow", "module": pkg, "program": "\n".join(lines), "params": params,
            **({"wrapper": _WRAPPER[0]} if _WRAPPER else {})}


# -- generated wrappers (auto-wrap fallback) -----------------------------------------------------------
WRAPPER_MODULE = "cognex_wrapper"
_WRAPPER: List[str] = []   # the wrapper's code while discovery runs on it (carried into the use case)


def _install_wrapper(code: str):
    """Load a generated wrapper module (plain functions over the package) as `cognex_wrapper`."""
    mod = sys.modules.get(WRAPPER_MODULE)
    if mod is not None and getattr(mod, "__cognex_code__", None) == code:
        return mod
    mod = types.ModuleType(WRAPPER_MODULE)
    mod.__cognex_code__ = code
    sys.modules[WRAPPER_MODULE] = mod
    exec(compile(code, f"<{WRAPPER_MODULE}>", "exec"), mod.__dict__)  # noqa: S102 - generated code, in the sandbox
    return mod


def _wrapper_functions(mod) -> List[Tuple[str, Any]]:
    return [(n, f) for n, f in vars(mod).items() if inspect.isfunction(f) and not n.startswith("_")
            and f.__module__ == WRAPPER_MODULE]


def _wrapper_tests(mod) -> Tuple[List[Tuple[str, Optional[str], int]], List[str]]:
    """Every function's docstring examples, run as tests: (snippets for discovery, failures)."""
    snippets, failures = [], []
    funcs = _wrapper_functions(mod)
    if not funcs:
        return [], ["the wrapper defines no public functions"]
    for k, (name, fn) in enumerate(funcs):
        try:
            examples = doctest.DocTestParser().get_examples(fn.__doc__ or "")
        except ValueError as exc:
            failures.append(f"{name}(): its docstring example can't be parsed ({exc})")
            continue
        if not examples:
            failures.append(f"{name}(): no docstring example")
            continue
        tns = {"__name__": "__cognex_wrapper_test__", **{n: f for n, f in funcs}, WRAPPER_MODULE: mod}
        for ex in examples:
            try:
                with _Budget(EXAMPLE_SECONDS):
                    _seed()
                    exec(compile(ex.source, "<wrapper example>", "exec"), tns)  # noqa: S102 - sandbox
            except BaseException as exc:  # noqa: BLE001
                failures.append(f"{name}(): `{ex.source.strip()[:80]}` raised {_exc_text(exc)}")
                break
        snippets += [(ex.source, None, 2000 + k) for ex in examples]
    return snippets, failures


def _run_check(check: str, ns: dict) -> Optional[str]:
    """A generated example's own check (asserts about `result`): None if it passes, else why not."""
    if not (check or "").strip():
        return "it has no check"
    env = dict(ns)
    import math as _math
    import statistics as _statistics
    env.setdefault("math", _math)
    env.setdefault("statistics", _statistics)
    if "np" not in env:
        try:
            import numpy
            env["np"] = numpy
        except ImportError:
            pass
    try:
        with _Budget(EXAMPLE_SECONDS):
            exec(compile(check, "<check>", "exec"), env)  # noqa: S102 - generated code, in the sandbox
    except AssertionError as exc:
        return f"its check failed ({str(exc)[:120] or check.strip().splitlines()[0][:120]})"
    except BaseException as exc:  # noqa: BLE001
        return f"its check raised {_exc_text(exc, 120)}"
    return None


def run_workflow(spec: dict, inputs: dict) -> Any:
    names = {p["name"] for p in spec["params"]}
    unknown = sorted(set(inputs) - names)
    if unknown:
        raise InputError(f"unknown input(s) {unknown}; this operation accepts {sorted(names)}")
    values, extra = {}, {}
    for p in spec["params"]:
        if p.get("extra") and p["name"] not in inputs:
            continue
        value = inputs.get(p["name"], p.get("default"))
        try:
            (extra if p.get("extra") else values)[p["name"]] = convert_in(value, p.get("convert"))
        except (InputError, TypeError, ValueError) as exc:
            raise InputError(f"input '{p['name']}': {exc}") from None
    ns = {"__name__": "__cognex_workflow__"}
    if spec.get("wrapper"):   # an auto-wrapped operation: its generated module first
        _install_wrapper(spec["wrapper"])
    module = importlib.import_module(spec["module"].split(".")[0])
    ns.update({k: getattr(module, k) for k in dir(module) if not k.startswith("_")})
    ns.update({spec["module"].split(".")[0]: module, "__cognex_in__": values, "__cognex_extra__": extra,
               "__cognex_printed__": _printed, "__cognex_seed__": _seed})
    exec(compile(spec["program"], "<workflow>", "exec"), ns)  # noqa: S102 - the documented use case, in the sandbox
    return ns.get("__cognex_result__")


def _trivial(value: Any, printed: bool) -> bool:
    """An empty result, or a loop's progress counter ("0 1 2 3 ..."): nothing a caller could use."""
    if value is None or value == "" or (isinstance(value, (list, dict, tuple)) and not value):
        return True
    if printed:
        lines = [str(l) for l in (value if isinstance(value, list) else [value])]
        if re.match(r"(?i)\s*(?:error|exception|traceback|warning|failed)\b", lines[0]):
            return True                                    # the README showing what an error looks like
        if all(re.match(r"(?i)\s*(?:step|epoch|iter(?:ation)?|frame|batch)\b", l) for l in lines):
            return True                                    # "step 1/10", "epoch 3: ..."
        tokens = " ".join(lines).split()
        if len(tokens) >= 3 and all(re.fullmatch(r"-?\d+", t) for t in tokens):
            nums = [int(t) for t in tokens]
            steps = {b - a for a, b in zip(nums, nums[1:])}
            return len(steps) == 1 and steps.pop() > 0     # 0 1 2 3 ...: a loop counter
    return False


def _only_shows(tree) -> bool:
    """print(x) / display(x) / assert x == ...: shows or checks a result, doesn't use it."""
    if tree.body and all(isinstance(st, ast.Assert) for st in tree.body):
        return True
    return len(tree.body) == 1 and isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Call)         and isinstance(tree.body[0].value.func, ast.Name) and tree.body[0].value.func.id in ("print", "display", "pprint")


def _is_data_param(p: dict) -> bool:
    """An input a caller sends to have work done on it, not a tuning setting or an optional extra."""
    return not p.get("extra") and not p.get("setting")


def _bumped(value: Any) -> Any:
    """The same data with every number changed (None when it holds no numbers)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value * 2 + 1
    if isinstance(value, float):
        return value * 1.5 + 1.0
    if isinstance(value, (list, tuple)):
        items = [_bumped(v) for v in value]
        return None if all(i is None for i in items) else [v if i is None else i for v, i in zip(value, items)]
    if isinstance(value, dict):
        items = {k: _bumped(v) for k, v in value.items()}
        return None if all(i is None for i in items.values()) else {k: value[k] if i is None else i
                                                                     for k, i in items.items()}
    return None


def _data_variants(value: Any) -> List[Any]:
    """Different data of the same shape, to see whether the operation's result depends on it."""
    out: List[Any] = []
    if isinstance(value, bool) or value is None:
        return out
    if isinstance(value, str):
        return [value + " x"] if value.strip() else []
    bumped = _bumped(value)
    if bumped is not None:
        out.append(bumped)
    if isinstance(value, list) and len(value) >= 2:
        out += [value[:-1], list(reversed(value))]
    if isinstance(value, dict):
        rev = {k: list(reversed(v)) if isinstance(v, list) else v for k, v in value.items()}
        if rev != value:
            out.append(rev)
        if len(value) >= 2:
            out.append(dict(list(value.items())[:-1]))   # one entry fewer
    return [v for v in out if v != value]


def _insensitive(spec: dict, sample: dict, got: Any) -> Optional[str]:
    """Why the operation isn't useful: run with different data, it returns the very same result. Only
    when at least two variations ran (a variation the library rejects says nothing either way)."""
    per_param = []
    for p in spec["params"]:
        if _is_data_param(p) and not p.get("file") and p.get("convert") != "file" and p["name"] in sample:
            per_param.append([(p["name"], v) for v in _data_variants(sample[p["name"]])[:3]])
    tries = [x for round_ in zip(*[q + [None] * (3 - len(q)) for q in per_param]) for x in round_ if x][:4]
    ran = 0
    for name, v in tries:
        if _out_of_time():
            return None
        try:
            with _Budget(EXAMPLE_SECONDS):
                out = to_json(run_workflow(spec, {**sample, name: v}))
        except BaseException:  # noqa: BLE001 - not valid data for this library
            continue
        ran += 1
        if not _close(out, got):
            return None
    if ran >= 2:
        names = sorted({n for n, _ in tries})
        return (f"it returns the same result for different {', '.join(names)[:80]}, so its inputs don't "
                f"change anything")
    return None


def _replay_fresh(spec: dict, sample: dict) -> Any:
    """Replay a use case in a new interpreter, as a real call would run it: the README's later examples
    (add_filter(...), caches, global settings) can't affect it. _MISSING if it fails."""
    import subprocess
    if _out_of_time():
        return _MISSING
    code = ("import json, sys\n"
            "d = json.loads(sys.stdin.read())\n"
            "sys.path[:0] = d['path']\n"
            "from app.imports import runner\n"
            "out = runner.to_json(runner.run_workflow(d['spec'], d['inputs']))\n"
            "sys.stdout.write('\\n' + json.dumps({'__cognex__': out}) + '\\n')\n")
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                              timeout=_Budget(EXAMPLE_SECONDS).seconds,
                              input=json.dumps({"path": [p for p in sys.path if p], "spec": spec, "inputs": sample}))
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
        return _MISSING
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith('{"__cognex__"'):
            try:
                return json.loads(line)["__cognex__"]
            except (ValueError, KeyError):
                return _MISSING
    return _MISSING


def _returns_itself(u: dict, ns: dict) -> bool:
    """True when a method call returned the object it was called on (a fluent fit(), configure(), ...)."""
    call = u.get("callee")
    if call is None or not isinstance(call.func, ast.Attribute):
        return False
    recv = call.func.value
    try:
        if isinstance(recv, ast.Name):
            return ns.get(recv.id) is u["value"]
        if isinstance(recv, ast.Call) and isinstance(recv.func, (ast.Name, ast.Attribute)) and not any(
                isinstance(n, ast.Call) for n in ast.walk(recv.func)):   # Cls(...).fit(x): built just now
            cls = eval(compile(ast.Expression(recv.func), "<recv>", "eval"), ns)  # noqa: S307 - a name lookup
            return inspect.isclass(cls) and isinstance(u["value"], cls)
    except Exception:  # noqa: BLE001
        return False
    return False


def _documented(units: List[dict], ns: dict, pkg: str, only: Optional[str] = None,
                check: bool = True, start: int = 0, end: Optional[int] = None,
                objects: Optional[bool] = None) -> Tuple[Optional[dict], List[str]]:
    """The first documented use case (README order, from `start` up to `end`) that replays through the
    production path with the documented result. Returns (result, what failed). objects=False: only
    results that are JSON as they are; objects=True: only library objects (returned as their fields)."""
    tried = []
    for t, u in enumerate(units):
        if t < start:
            continue
        if end is not None and t >= end:
            break
        if not (u["ok"] and u["related"] and u["value"] is not None) or UTILITY.match(u.get("label") or ""):
            continue
        made = _value_node(u["tree"])[1]
        if made and any(v["ok"] and v["block"] == u["block"] and v["tree"] is not None and not _only_shows(v["tree"])
                        and made in _names(v["tree"], ast.Load) for v in units[t + 1:]):
            continue   # setup: its result feeds a later step of the same example (img -> model.infer_image(img))
        later = [k for k in range(t + 1, len(units)) if units[k]["ok"] and units[k]["block"] == u["block"]
                 and units[k]["tree"] is not None and units[k].get("related") and units[k]["value"] is not None]
        if any(t in _slice(units, k, ns) for k in later):
            continue   # setup: a later step of the same example depends on it (model.load_state_dict(...))
        if _returns_itself(u, ns):
            continue   # setup: model.fit(X) / Pelt().fit(x) returns the object it was called on
        if only and u.get("label") != only:
            continue
        try:
            want = to_json(u["value"])
        except OutputError:
            continue
        if objects is not None and objects == _plain_json(u["value"]):
            continue
        cut = len(json.dumps(want)) > 200_000
        if cut and not _data_inputs(units, t, ns):
            tried.append(f"{u.get('label')}(): its documented result is too large to publish")
            continue
        if _trivial(want, bool(u.get("printed"))):
            tried.append(f"{u.get('label')}(): the documented example returns {json.dumps(want)[:60]}, "
                         f"nothing a caller could use")
            continue
        expected, has_expected = _parse_expect(u["expect"])
        if u.get("printed") and u["expect"]:
            has_expected = True
            expected = want if " ".join(u["expect"].split()) == " ".join(
                "\n".join(want if isinstance(want, list) else [want]).split()) else u["expect"]
        if has_expected and not _close(want, expected):
            tried.append(f"{u['label']}(): returned {json.dumps(want)[:80]}, the documentation says {u['expect'][:80]}")
            continue
        if not check:   # only asking whether there is a candidate at all
            return {"ok": True, "unit": t}, tried
        if _out_of_time():
            tried.append(f"{u.get('label')}(): discovery's time ran out before its result could be checked")
            break
        spec = _use_case(units, t, ns, pkg)
        cut = cut or any(p.get("data") and len(json.dumps(p["default"])) > 50_000 for p in spec["params"])
        if cut:   # the README's data is too large to publish (or makes the result so): check on the first rows
            for p in spec["params"]:
                if p.get("data") and isinstance(p["default"], list) and len(p["default"]) > SAMPLE_ITEMS:
                    p["default"] = p["default"][:SAMPLE_ITEMS]
            try:
                with _Budget(EXAMPLE_SECONDS):
                    want = to_json(run_workflow(spec, {q["name"]: q["default"] for q in spec["params"]
                                                       if not q.get("extra") and (q["required"] or not q.get("file"))}))
            except BaseException as exc:  # noqa: BLE001
                tried.append(f"{u.get('label')}(): with less data the example raised {type(exc).__name__}: "
                             f"{str(exc)[:100]}")
                continue
            if len(json.dumps(want)) > 200_000 or _trivial(want, False):
                tried.append(f"{u.get('label')}(): its result is too large to publish even with less data")
                continue
        if len(spec["program"]) > MAX_PROGRAM:
            continue
        if not spec["params"]:
            tried.append(f"{u.get('label')}(): the documented example takes no inputs, so it would always "
                         f"return the same thing")
            continue
        if not any(_is_data_param(p) for p in spec["params"]):
            tried.append(f"{u.get('label')}(): its only inputs are settings ("
                         + ", ".join(p["name"] for p in spec["params"] if not p.get("extra"))[:80]
                         + "), not data to work on")
            continue
        _progress(f"replaying documented example {t + 1} ({u.get('label')}) to check its result")
        sample = {p["name"]: p["default"] for p in spec["params"]
                  if not p.get("extra") and (p["required"] or not p.get("file"))}
        if len(json.dumps(sample)) > 250_000:
            tried.append(f"{u['label']}(): its example inputs are too large to publish")
            continue
        try:
            with _Budget(EXAMPLE_SECONDS):
                got = to_json(run_workflow(spec, sample))
        except BaseException as exc:  # noqa: BLE001
            got = _replay_fresh(spec, sample)   # later examples may have changed the library's global state
            if got is _MISSING:
                tried.append(f"{u['label']}(): replaying the example raised {type(exc).__name__}: {str(exc)[:120]}")
                continue
            fresh = got
        else:
            # A real call runs in a new process: an example that only gives its result after other README
            # steps changed the library's global settings (setup(mu=...), a global backend) isn't repeatable.
            fresh = _replay_fresh(spec, sample)
        if fresh is not _MISSING:
            if not _close(fresh, want):
                tried.append(f"{u['label']}(): in a fresh process the example returns {json.dumps(fresh)[:80]}, "
                             f"not the documented {json.dumps(want)[:80]} (it depends on state set by other steps)")
                continue
            got = fresh
        if not _close(got, want):
            tried.append(f"{u['label']}(): replaying the example returned {json.dumps(got)[:80]}, not "
                         f"{json.dumps(want)[:80]} (not repeatable)")
            continue
        same = _insensitive(spec, sample, got)
        if same:
            tried.append(f"{u['label']}(): {same}")
            continue
        schema = {"type": "object", "properties": {p["name"]: p["schema"] for p in spec["params"]},
                  "required": [p["name"] for p in spec["params"] if p["required"]]}
        label = u["label"] if re.fullmatch(r"[A-Za-z_]\w{0,59}", u.get("label") or "") else "run"
        return ({"ok": True, "kind": "workflow", "function": label, "module": pkg, "program": spec["program"],
                 "params": [{k: v for k, v in p.items() if k != "file" and not (k == "default" and p["required"]
                                                                               and not p.get("file"))}
                            for p in spec["params"]],
                 "input_schema": schema, "sample_inputs": sample, "sample_output": {"result": got},
                 "sample_source": "documented example", "expected_checked": True,
                 "signature": f"{label}({', '.join(p['name'] for p in spec['params'])})"[:300],
                 "summary": ""}, tried)
    return None, tried


# -- discovery -----------------------------------------------------------------------------------------
def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _first_line(doc: Optional[str]) -> str:
    for line in (doc or "").strip().splitlines():
        s = line.strip()
        if s:
            return s[:300]
    return ""


SKIP_SUBMODULES = {"tests", "test", "testing", "conftest", "setup", "examples", "example", "docs", "benchmarks",
                   "benchmark", "scripts", "cli", "__main__", "main", "gui", "app", "server", "demo", "demos"}
UTILITY = re.compile(r"^(show_\w*|print_\w*|get_includes?|get_lib\w*|get_version\w*|versions?|verify|self_?test|test\w*|"
                     r"about|cite|citation|info|license|help|doctor|debug\w*|setup\w*|main|run_tests?|configure\w*|"
                     r"set_\w+|enable_\w+|disable_\w+|reset\w*|seed\w*|cleanup|close)$")
MAX_CLASSES, MAX_METHODS, MAX_TRIES = 15, 12, 8
# Never an operation on its own: charts, printing, test and setup helpers (a user can still name one).
NOT_OPERATION = re.compile(r"^(plot|draw|render|display|show|print|visuali[sz]e|animate|imshow|savefig|test|setup)"
                           r"(_\w*)?$|^(plot|draw|render|test)\w*$|\w*_(plot|plots|figure|chart|fig|show)$")
NOT_OPERATION_MODULE = re.compile(r"(^|\.)(plot\w*|plotting|vis|viz|visuali[sz]\w*|draw\w*|graphics|gui|"
                                  r"tests?|testing|setup|examples?|benchmarks?)(\.|$)")


def _excluded(c: dict) -> Optional[str]:
    """Why a candidate is never offered as an operation (None if it may be)."""
    if NOT_OPERATION.match(c["attr"]) or UTILITY.match(c["attr"]):
        return "a plotting, printing, test or setup helper"
    where = getattr(c["fn"], "__module__", None) or c.get("module") or ""
    if NOT_OPERATION_MODULE.search(where):
        return f"lives in {where}, a plotting/test/setup module"
    if c["kind"] != "function" and NOT_OPERATION.match(c["owner"].__name__.lower()):
        return "a method of a plotting/test helper class"
    return None


def _import_submodules(module, pkg: str, limit: int = 60) -> None:
    """Import the package's public submodules (functions and classes often live there, not at the top)."""
    import pkgutil
    path = getattr(module, "__path__", None)
    if not path:
        return
    try:
        infos = list(pkgutil.walk_packages(path, pkg + ".", onerror=lambda name: None))
    except BaseException:  # noqa: BLE001 - a subpackage failing to import while walking
        infos = []
    n = 0
    for info in infos:
        parts = info.name.split(".")[1:]
        if any(p.startswith("_") or p in SKIP_SUBMODULES for p in parts):
            continue
        if n >= limit:
            break
        n += 1
        try:
            importlib.import_module(info.name)
        except BaseException:  # noqa: BLE001 - optional extras, platform-specific modules
            pass


def _ours(obj, pkg: str) -> bool:
    return (getattr(obj, "__module__", "") or "").split(".")[0] == pkg


def _candidates(module, pkg: str) -> Dict[str, Dict[str, Any]]:
    """Callable candidates: {name: {fn, kind (function | method | static), owner, attr, module}}.
    Functions at the top level, else in submodules; public methods of the package's classes
    (top-level classes, else those in submodules)."""
    names = getattr(module, "__all__", None)
    if not isinstance(names, (list, tuple)):
        names = [n for n in dir(module) if not n.startswith("_")]
    top = {n: getattr(module, n, None) for n in names if isinstance(n, str) and not n.startswith("_")}
    funcs = {n: (o, pkg) for n, o in top.items() if inspect.isfunction(o) and _ours(o, pkg)}
    classes = {n: (o, pkg) for n, o in top.items() if inspect.isclass(o) and _ours(o, pkg)}
    want_funcs, want_classes = not funcs, not classes
    if want_funcs or want_classes:   # nothing of that kind at the top: look in the submodules
        _import_submodules(module, pkg)
        for modname, mod in sorted(sys.modules.items()):
            if not modname.startswith(pkg + ".") or any(p.startswith("_") for p in modname.split(".")[1:]):
                continue
            for n, obj in list(vars(mod).items()):
                if n.startswith("_") or getattr(obj, "__module__", None) != modname:
                    continue
                if want_funcs and inspect.isfunction(obj):
                    funcs.setdefault(n, (obj, modname))
                elif want_classes and inspect.isclass(obj):
                    classes.setdefault(n, (obj, modname))
    out: Dict[str, Dict[str, Any]] = {}
    for n, (fn, modname) in funcs.items():
        out[n] = {"fn": fn, "kind": "function", "owner": None, "attr": n, "module": modname}
    kept = 0
    for cname, (cls, modname) in classes.items():
        if issubclass(cls, (BaseException, enum.Enum)) or kept >= MAX_CLASSES:
            continue
        kept += 1
        methods = 0
        for attr in dir(cls):
            if attr.startswith("_") or methods >= MAX_METHODS:
                continue
            try:
                raw = inspect.getattr_static(cls, attr)
            except AttributeError:
                continue
            if isinstance(raw, staticmethod) and inspect.isfunction(raw.__func__) and _ours(raw.__func__, pkg):
                kind, fn = "static", raw.__func__
            elif isinstance(raw, classmethod) and _ours(raw.__func__, pkg):
                kind, fn = "static", getattr(cls, attr)              # bound to the class already
            elif inspect.isfunction(raw) and _ours(raw, pkg):
                kind, fn = "method", raw
            else:
                continue
            methods += 1
            out[f"{cname}.{attr}"] = {"fn": fn, "kind": kind, "owner": cls, "attr": attr, "module": modname,
                                     "raw": raw}
    return out


class Recorder:
    def __init__(self):
        self.calls: Dict[str, List[dict]] = {}
        self.current_expect: Optional[str] = None
        self.inits: Dict[int, Tuple[tuple, dict]] = {}
        self.keep: List[Any] = []   # instances stay alive while recording (stable ids)

    def _record(self, name, entry, fn, args, kwargs):
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - record and re-raise
            entry["error"] = f"{type(exc).__name__}: {exc}"[:300]
            if len(self.calls.setdefault(name, [])) < MAX_CALLS_RECORDED:
                self.calls[name].append(entry)
            raise
        entry["result"] = result
        if len(self.calls.setdefault(name, [])) < MAX_CALLS_RECORDED:
            self.calls[name].append(entry)
        return result

    def wrap(self, name: str, fn):
        rec = self

        def wrapper(*args, **kwargs):
            return rec._record(name, {"args": args, "kwargs": kwargs, "expect": rec.current_expect}, fn, args, kwargs)

        wrapper.__wrapped__ = fn
        wrapper.__name__ = getattr(fn, "__name__", name)
        wrapper.__doc__ = fn.__doc__
        return wrapper

    def wrap_method(self, name: str, fn):
        rec = self

        def wrapper(self_, *args, **kwargs):
            entry = {"args": args, "kwargs": kwargs, "expect": rec.current_expect, "init": rec.inits.get(id(self_))}
            return rec._record(name, entry, lambda *a, **k: fn(self_, *a, **k), args, kwargs)

        wrapper.__wrapped__ = fn
        wrapper.__name__ = getattr(fn, "__name__", name)
        wrapper.__doc__ = fn.__doc__
        return wrapper

    def wrap_init(self, cls):
        rec, orig = self, cls.__init__

        def init(self_, *args, **kwargs):
            if id(self_) not in rec.inits:
                rec.inits[id(self_)] = (args, kwargs)
                rec.keep.append(self_)
            return orig(self_, *args, **kwargs)

        init.__wrapped__ = orig
        return init


def _code_blocks(readme: str) -> List[str]:
    blocks = re.findall(r"```(?:python|py|pycon|python3)?[^\n]*\n(.*?)```", readme, flags=re.S)
    blocks += re.findall(r"::\n\n((?:[ \t]+.*\n|\n)+)", readme)  # reStructuredText literal blocks
    blocks += re.findall(r"(?m)^\.\. (?:code|code-block|sourcecode|doctest)::[^\n]*\n(?:[ \t]+:\w[\w-]*:.*\n)*\n"
                         r"((?:[ \t]+.*\n|[ \t]*\n)+)", readme)  # reStructuredText code directives
    return [b for b in blocks if "(" in b][:40]


def _statements(block: str) -> List[Tuple[str, Optional[str]]]:
    """(source, expected output) pairs from a README block; accepts '>>> ' doctest style and the
    common '>> value' / '# => value' output notes."""
    import textwrap
    block = textwrap.dedent(block)
    if ">>>" in block:
        try:
            return [(ex.source, ex.want.strip() or None) for ex in doctest.DocTestParser().get_examples(block)]
        except ValueError:
            return []
    out: List[Tuple[str, Optional[str]]] = []
    pending: List[str] = []
    lines = block.splitlines()
    for k, line in enumerate(lines):
        m = re.match(r"^\s*(?:>>|#\s*=>|#\s*->|# Output:|# returns)\s*(.+)$", line)
        if m and out and not pending:
            src, _ = out[-1]
            out[-1] = (src, m.group(1).split("#")[0].strip())
            continue
        pending.append(line)
        src = "\n".join(pending)
        try:
            ast.parse(src)
        except SyntaxError:
            continue
        nxt = next((l for l in lines[k + 1:] if l.strip() and not l.lstrip().startswith("#")), None)
        if nxt is not None and (nxt[:1] in (" ", "\t") or re.match(r"(else|elif|except|finally)\b", nxt)):
            continue   # the indented body (or else/except part) of this statement continues
        if src.strip():
            out.append((src, None))
        pending = []
    return out


def _run_examples(snippets: List[Tuple[str, Optional[str]]], ns: dict, rec: Recorder) -> None:
    for src, expect in snippets[:200]:
        rec.current_expect = expect
        try:
            code = compile(src, "<example>", "exec")
            exec(code, ns)  # noqa: S102 - untrusted README code, inside the sandbox by design
        except BaseException:  # noqa: BLE001
            pass
        finally:
            rec.current_expect = None


def _parse_expect(text: Optional[str]):
    if not text:
        return None, False
    try:
        return ast.literal_eval(text.strip()), True
    except (ValueError, SyntaxError, RecursionError):
        return None, False


def _close(a, b) -> bool:
    if isinstance(a, dict) and isinstance(b, dict) and "image_png_base64" in a and "image_png_base64" in b:
        return a.get("shape") == b.get("shape") and a.get("dtype") == b.get("dtype") and a.get("size") == b.get("size")
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-9)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_close(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_close(a[k], b[k]) for k in a)
    return a == b


def _synth(schema: dict) -> Any:
    if "enum" in schema:
        return schema["enum"][0]
    if "anyOf" in schema:
        for s in schema["anyOf"]:
            if s.get("type") != "null":
                return _synth(s)
    t = schema.get("type")
    if t == "string":
        return "Cognex example"
    if t == "integer":
        return 3
    if t == "number":
        return 1.5
    if t == "boolean":
        return False
    if t == "array":
        if "prefixItems" in schema:
            return [_synth(s) for s in schema["prefixItems"]]
        item = schema.get("items") or {"type": "number"}
        return [_synth(item) for _ in range(3)]
    if t == "object":
        return {}
    return None


def _signature(fn, skip_first: bool = False) -> inspect.Signature:
    sig = inspect.signature(fn)
    if skip_first:   # an instance method: drop `self`
        sig = sig.replace(parameters=list(sig.parameters.values())[1:])
    return sig


def _plan_params(fn, observed: Optional[dict], skip_first: bool = False) -> Tuple[Optional[list], Optional[str]]:
    """Per-parameter plan [{name, schema, convert, required, kind, default}] or (None, reason)."""
    try:
        sig = _signature(fn, skip_first)
    except (TypeError, ValueError):
        return None, "its signature can't be read"
    try:
        hints = typing.get_type_hints(fn)
    except Exception:  # noqa: BLE001 - unresolvable forward references etc.
        hints = {}
    plan = []
    for p in sig.parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        required = p.default is p.empty
        schema = conv = None
        if p.name in hints:
            schema, conv = schema_for_type(hints[p.name])
        if schema is None and not required:
            schema, conv = schema_for_value(p.default)
        if schema is None and observed and p.name in observed:
            schema, conv = schema_for_value(observed[p.name])
        if schema is None:
            if required:
                return None, f"parameter '{p.name}' has no type information and no documented example value"
            continue  # optional parameter Cognex can't express: left at its default
        entry = {"name": p.name, "schema": schema, "convert": conv, "required": required,
                 "positional_only": p.kind == p.POSITIONAL_ONLY}
        if not required:
            try:
                entry["schema"] = {**schema, "default": to_json(p.default)}
            except OutputError:
                pass
        plan.append(entry)
    return plan, None


def _bind_observed(fn, call: dict, skip_first: bool = False) -> Optional[dict]:
    try:
        bound = _signature(fn, skip_first).bind(*call["args"], **call["kwargs"])
    except (TypeError, ValueError):
        return None
    return dict(bound.arguments)


def call_with_plan(fn, params: list, inputs: dict) -> Any:
    args, kwargs = [], {}
    for p in params:
        if p.get("init_arg"):   # a constructor argument: used to build the instance (_init_kwargs)
            continue
        if p["name"] not in inputs:
            if p["required"]:
                raise InputError(f"missing required input '{p['name']}'")
            continue
        try:
            value = convert_in(inputs[p["name"]], p.get("convert"))
        except InputError as exc:
            raise InputError(f"input '{p['name']}': {exc}") from None
        except (TypeError, ValueError) as exc:
            raise InputError(f"input '{p['name']}': {exc}") from None
        if p.get("positional_only"):
            args.append(value)
        else:
            kwargs[p["name"]] = value
    return fn(*args, **kwargs)


def _resolve(module_name: str, function: str):
    module = importlib.import_module(module_name)
    obj = module
    for part in function.split("."):
        obj = getattr(obj, part)
    return obj


def _instrument(cands: Dict[str, Dict[str, Any]], module, pkg: str, rec: "Recorder") -> List[Any]:
    """Wrap every candidate so README examples record real calls; returns the undo list."""
    undo: List[Any] = []
    mods = [module] + [m for n, m in list(sys.modules.items()) if n.startswith(pkg + ".")]
    for name, c in cands.items():
        if c["kind"] == "function":
            wrapped = rec.wrap(name, c["fn"])
            for mod in mods:
                if getattr(mod, c["attr"], None) is c["fn"]:
                    setattr(mod, c["attr"], wrapped)
                    undo.append((mod, c["attr"], c["fn"], True))
            continue
        cls = c["owner"]
        try:
            if c["kind"] == "method":
                setattr(cls, c["attr"], rec.wrap_method(name, c["fn"]))
            else:
                setattr(cls, c["attr"], staticmethod(rec.wrap(name, c["fn"])))
            undo.append((cls, c["attr"], c["raw"], True))
        except (TypeError, AttributeError):  # extension types can't be patched
            continue
    for cls in {id(c["owner"]): c["owner"] for c in cands.values() if c["kind"] == "method"}.values():
        try:
            had = "__init__" in cls.__dict__
            raw = cls.__dict__.get("__init__")
            setattr(cls, "__init__", rec.wrap_init(cls))
            undo.append((cls, "__init__", raw, had))
        except (TypeError, AttributeError):
            continue
    return undo


def _restore(undo: List[Any]) -> None:
    for obj, attr, original, had in reversed(undo):
        try:
            if had:
                setattr(obj, attr, original)
            else:
                delattr(obj, attr)
        except (TypeError, AttributeError):
            pass


def _ctor_required(cls) -> bool:
    try:
        sig = inspect.signature(cls)
    except (TypeError, ValueError):
        return True
    return any(p.default is p.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in sig.parameters.values())


def _score(name: str, c: dict, rec: "Recorder", keys: set, readme: str) -> dict:
    ok_calls = [x for x in rec.calls.get(name, []) if "error" not in x]
    attr, method = c["attr"], c["kind"] != "function"
    score, reasons = 0.0, []

    def add(points, why_):
        nonlocal score
        score += points
        reasons.append(f"{why_} {points:+g}")
    if _norm(attr) in keys:
        add(5, "named like the package")
    if method and _norm(c["owner"].__name__) in keys:
        add(2, "its class is named like the package")
    if ok_calls:
        add(3, "called successfully by a documented example")
    if c["fn"].__doc__:
        add(1, "has a docstring")
    if re.search(rf"\b{re.escape(attr)}\(", readme):
        add(1, "called in the README")
    elif method and re.search(rf"\b{re.escape(c['owner'].__name__)}\(", readme):
        add(1, "its class is built in the README")
    try:
        n_args = len([q for q in _signature(c["fn"], c["kind"] == "method").parameters.values()
                      if q.kind not in (q.VAR_POSITIONAL, q.VAR_KEYWORD)])
    except (TypeError, ValueError):
        n_args = -1
    if n_args == 0:
        add(-2, "takes no inputs")
    if set(re.split(r"_+", attr.lower())) & IO_WORDS:
        add(-4, "reads, writes or configures rather than computes")
    if UTILITY.match(attr):
        add(-8, "a utility helper")
    if method:
        add(-1, "needs an instance")
    excluded = _excluded(c)
    if excluded:
        add(-20, f"excluded: {excluded}")
    skip = c["kind"] == "method"
    observed = _bind_observed(c["fn"], ok_calls[0], skip_first=skip) if ok_calls else None
    params, why = _plan_params(c["fn"], observed, skip_first=skip)
    init, init_why = None, None
    if c["kind"] == "method":
        recorded = ok_calls[0].get("init") if ok_calls else None
        init, init_why = _constructor(c["owner"], recorded)
        if init_why:
            params, why = None, init_why
        elif params is not None:   # the constructor's arguments are inputs too (defaults: the values used here)
            taken = {p["name"] for p in params}
            for q in init.pop("params", []):
                params.append({**q, "name": q["name"] if q["name"] not in taken else f"init_{q['name']}",
                               "init_arg": q["name"], "required": False,
                               "schema": {**q["schema"], "default": init["kwargs"].get(q["name"])}
                               if q["name"] in init["kwargs"] else q["schema"]})
        else:
            init.pop("params", None)
    return {"name": name, "fn": c["fn"], "kind": c["kind"], "owner": c["owner"], "attr": attr, "module": c["module"],
            "score": score, "reasons": reasons, "excluded": excluded, "calls": ok_calls, "params": params,
            "why": why, "observed": observed, "init": init}


def _constructor(cls, recorded) -> Tuple[Optional[dict], Optional[str]]:
    """How to build the instance a method runs on: {"args", "kwargs", "params"} or (None, why not).
    The README's constructor call when there is one, else values from the constructor's own types and
    defaults. `params` plans every constructor argument so a caller can override it."""
    try:
        sig = inspect.signature(cls)
    except (TypeError, ValueError):
        sig = None
    observed = None
    if recorded is not None:
        try:
            bound = sig.bind(*recorded[0], **recorded[1]) if sig is not None else None
        except TypeError:
            bound = None
        if bound is None:   # can't name the arguments: replay them as written, nothing to override
            try:
                return {"args": to_json(list(recorded[0])), "kwargs": to_json(dict(recorded[1])), "params": []}, None
            except OutputError as exc:
                return None, f"its constructor arguments in the README can't be expressed as JSON ({exc})"
        observed = dict(bound.arguments)
    plan, why = (_plan_params(cls.__init__, observed, skip_first=True) if sig is not None
                 and inspect.isfunction(getattr(cls, "__init__", None)) else ([], None))
    if plan is None:
        if observed is not None:
            try:
                return {"args": [], "kwargs": to_json(observed), "params": []}, None
            except OutputError as exc:
                return None, f"its constructor arguments in the README can't be expressed as JSON ({exc})"
        if _ctor_required(cls):
            return None, f"{cls.__name__}() needs constructor arguments: {why}"
        return {"args": [], "kwargs": {}, "params": []}, None
    kwargs = {}
    for q in plan:
        if observed is not None and q["name"] in observed:
            try:
                kwargs[q["name"]] = to_json(observed[q["name"]])
            except OutputError as exc:
                return None, f"its constructor argument '{q['name']}' can't be expressed as JSON ({exc})"
        elif q["required"]:
            kwargs[q["name"]] = _synth(q["schema"])   # from its type: a caller can override it
    return {"args": [], "kwargs": kwargs, "params": [q for q in plan if not q.get("positional_only")]}, None


def _init_kwargs(init: dict, params: list, inputs: dict) -> dict:
    """The constructor's keyword arguments: the saved values, with any the caller passed instead."""
    kwargs = dict(init.get("kwargs") or {})
    for p in params:
        if p.get("init_arg") and p["name"] in inputs:
            try:
                kwargs[p["init_arg"]] = convert_in(inputs[p["name"]], p.get("convert"))
            except (InputError, TypeError, ValueError) as exc:
                raise InputError(f"input '{p['name']}': {exc}") from None
        elif p.get("init_arg") and p["init_arg"] in kwargs:
            kwargs[p["init_arg"]] = convert_in(kwargs[p["init_arg"]], p.get("convert"))
    return kwargs


def _bound(chosen: dict, inputs: Optional[dict] = None):
    """The callable a request runs: the function, or the method of an instance built like the README's."""
    if chosen["kind"] == "function":
        return chosen["fn"]
    if chosen["kind"] == "static":
        return getattr(chosen["owner"], chosen["attr"])
    inst = chosen["owner"](*chosen["init"]["args"], **_init_kwargs(chosen["init"], chosen["params"] or [], inputs or {}))
    return getattr(inst, chosen["attr"])


def _attempt(chosen: dict) -> dict:
    label = chosen["name"]
    params = chosen["params"]
    properties = {p["name"]: p["schema"] for p in params}
    schema = {"type": "object", "properties": properties, "required": [p["name"] for p in params if p["required"]]}
    expected, has_expected = None, False
    if chosen["observed"] is not None:
        call_ = chosen["calls"][0]
        sample = {}
        for p in params:
            if p["name"] in chosen["observed"]:
                try:
                    sample[p["name"]] = to_json(chosen["observed"][p["name"]])
                except OutputError:
                    pass
        expected, has_expected = _parse_expect(call_.get("expect"))
        if not has_expected:
            try:
                expected, has_expected = to_json(call_["result"]), True  # what the documented call returned
            except OutputError:
                pass
        source = "documented example"
    else:
        sample = {p["name"]: _synth(p["schema"]) for p in params if p["required"]}
        source = "generated from parameter types"
    try:
        import jsonschema
        jsonschema.validate(sample, schema)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "test_failed",
                "reason": f"{label}(): the sample inputs don't match the inferred schema: {str(exc)[:300]}"}
    try:  # through the production path: JSON inputs -> converters -> (instance ->) call -> JSON output
        result = call_with_plan(_bound(chosen, sample), params, sample)
    except InputError as exc:
        return {"ok": False, "code": "test_failed", "reason": f"Test call of {label}() rejected the sample "
                                                              f"inputs: {exc}"[:600]}
    except BaseException as exc:  # noqa: BLE001
        return {"ok": False, "code": "test_failed",
                "reason": f"Test call {label}({json.dumps(sample)[:200]}) raised {type(exc).__name__}: {str(exc)[:300]}"}
    if result is None:
        return {"ok": False, "code": "unsupported_output",
                "reason": f"{label}() returned nothing, so there is no result to give back over the API."}
    try:
        output = to_json(result)
    except OutputError as exc:
        return {"ok": False, "code": "unsupported_output", "reason": f"{label}(): {exc}."}
    if has_expected and not _close(output, expected):
        return {"ok": False, "code": "test_failed",
                "reason": f"Test call of {label}() returned {json.dumps(output)[:200]} but the documentation says "
                          f"{json.dumps(expected)[:200]}."}
    try:
        sig = str(_signature(chosen["fn"], chosen["kind"] == "method"))
    except (TypeError, ValueError):
        sig = "(...)"
    summary = _first_line(chosen["fn"].__doc__) or (_first_line(chosen["owner"].__doc__) if chosen["owner"] else "")
    return {"ok": True, "function": label, "module": chosen["module"], "init": chosen["init"],
            "signature": f"{label}{sig}"[:300], "summary": summary,
            "params": params, "input_schema": schema, "sample_inputs": sample, "sample_output": {"result": output},
            "sample_source": source, "expected_checked": has_expected}


def _context(scored: List[dict], limit: int = 15) -> List[dict]:
    """What an example writer needs about the best candidates: name, signature, docstring, and for a
    method the constructor's signature (plain text, trimmed)."""
    out = []
    for c in [c for c in scored if not c["excluded"]][:limit]:
        try:
            sig = str(_signature(c["fn"], c["kind"] == "method"))
        except (TypeError, ValueError):
            sig = "(...)"
        item = {"name": c["name"], "module": getattr(c["fn"], "__module__", "") or "", "signature": sig[:300],
                "doc": inspect.cleandoc(c["fn"].__doc__ or "")[:600]}
        if c["kind"] == "method":
            try:
                item["constructor"] = f"{c['owner'].__name__}{inspect.signature(c['owner'])}"[:300]
            except (TypeError, ValueError):
                pass
            item["class_doc"] = inspect.cleandoc(c["owner"].__doc__ or "")[:300]
        out.append(item)
    return out


def discover(payload: dict) -> dict:
    pkg, repo_name = payload["module"], payload.get("repo_name", "")
    import time
    _DEADLINE[:] = [_STARTED + float(payload["time_budget"])] if payload.get("time_budget") else []
    if payload.get("scratch"):
        os.environ["COGNEX_SCRATCH"] = payload["scratch"]
    _progress(f"importing {pkg}")
    try:
        module = importlib.import_module(pkg)
    except ModuleNotFoundError as exc:
        missing = (exc.name or "").split(".")[0]
        if missing and missing != pkg:
            return {"ok": False, "code": "unsupported_dependency", "missing_module": missing,
                    "reason": f"Importing the package needs '{missing}', which isn't a declared dependency or "
                              f"has no prebuilt package."}
        return {"ok": False, "code": "import_failed", "reason": f"The package couldn't be imported: {exc}"[:500]}
    except BaseException as exc:  # noqa: BLE001
        return {"ok": False, "code": "import_failed",
                "reason": f"Importing the package failed: {type(exc).__name__}: {exc}"[:500]}

    cands = _candidates(module, pkg)
    # A compiled package (C++/Rust classes) can show no Python-level functions: its README and generated
    # examples still run; only when none of them works is there nothing to call.
    rec = Recorder()
    undo = _instrument(cands, module, pkg, rec)
    readme = payload.get("readme") or ""
    snippets: List[Tuple[str, Optional[str], int]] = []
    for b, block in enumerate(_code_blocks(readme)):          # the README first: its examples are the use cases
        snippets += [(src, exp, b) for src, exp in _statements(block)]
    for k, c in enumerate(cands.values()):  # then docstring examples: doctests and ``inline(calls)``
        doc = c["fn"].__doc__ or ""
        try:
            snippets += [(ex.source, ex.want.strip() or None, 1000 + k)
                         for ex in doctest.DocTestParser().get_examples(doc)]
        except ValueError:
            pass
        snippets += [(m, None, 1000 + k) for m in re.findall(rf"``({re.escape(c['attr'])}\(.*?\))``", doc)]
    ns: Dict[str, Any] = {"__name__": "__cognex_examples__", pkg: module}
    ns.update({k: getattr(module, k) for k in dir(module) if not k.startswith("_")})
    # An entry point must name something callable here (a function, Class.method, or a method name);
    # anything else (the package or repo name, a typo) is ignored and the operation is found as usual.
    entry = payload.get("entry_point")
    entry_ignored = None
    if entry and entry not in cands and entry.split(".")[-1] not in {c["attr"] for c in cands.values()}:
        entry_ignored, entry = entry, None
    only = entry.split(".")[-1] if entry else None
    # The README, then examples/ and docs/, block by block: stop at the first block that yields a checked
    # use case, so an expensive example later in the docs never runs (or eats the time budget).
    # Generated examples (payload "synth") come after them, or alone ("skip_docs"); each must pass its own
    # check. A generated wrapper (payload "wrapper") must pass every docstring example, then its examples
    # are the use cases.
    real_pkg = pkg
    groups = [(_unwrap_main(snippets), "readme_example"),
              (_unwrap_main(_doc_snippets(payload.get("docs") or [])), "docs_example")]
    checks: Dict[int, str] = {}
    _WRAPPER[:] = []
    if payload.get("wrapper"):
        try:
            wmod = _install_wrapper(str(payload["wrapper"]))
        except BaseException as exc:  # noqa: BLE001
            _restore(undo)
            return {"ok": False, "code": "wrapper_failed",
                    "reason": f"The generated wrapper doesn't load: {type(exc).__name__}: {str(exc)[:300]}"}
        wsnips, failures = _wrapper_tests(wmod)
        if failures:
            _restore(undo)
            return {"ok": False, "code": "wrapper_failed", "failures": failures[:10],
                    "reason": "The generated wrapper's examples don't all pass: " + "; ".join(failures[:3])}
        _WRAPPER[:] = [str(payload["wrapper"])]
        pkg = WRAPPER_MODULE   # its functions are the operations (they call the package)
        ns = {"__name__": "__cognex_examples__", WRAPPER_MODULE: wmod, real_pkg: module,
              **dict(_wrapper_functions(wmod))}
        groups, only = [(wsnips, "auto_wrapper")], None
    elif payload.get("synth"):
        gen = []
        for k, ex in enumerate(payload["synth"][:5]):
            if isinstance(ex, dict) and isinstance(ex.get("code"), str):
                gen += [(src, None, 3000 + k) for src, _ in _statements(ex["code"])]
                checks[3000 + k] = str(ex.get("check") or "")
        groups = ([] if payload.get("skip_docs") else groups) + [(gen, "synthesized_example")]
    units: List[dict] = []
    found, tried_docs, path = None, [], None
    spans: List[Tuple[int, str, int]] = []   # (first unit, path, block) of each block that ran (and passed its check)
    outcomes: Dict[int, str] = {}   # generated example (block id) -> what happened to it
    try:
        for group, path in groups:
            blocks: Dict[int, list] = {}
            for sn in group:
                blocks.setdefault(sn[2], []).append(sn)
            for b in blocks.values():
                if _out_of_time():
                    tried_docs.append("discovery's time ran out before the remaining examples")
                    break
                first = len(units)
                units += _run_units(b, ns, rec, pkg, start=first)
                bid = b[0][2]
                if bid in checks:   # a generated example: it must do what it claims
                    broken = next((u for u in units[first:] if u.get("error")), None)
                    why = (f"`{ast.unparse(broken['tree']).splitlines()[0][:120] if broken.get('tree') else '?'}` "
                           f"raised {broken['error'][:900]}") if broken else _run_check(checks[bid], ns)
                    if why:
                        tried_docs.append(f"generated example {bid - 2999}: {why}")
                        outcomes[bid] = why
                        continue
                spans.append((first, path, bid))
                # Results that are data first; a library object (returned as its public fields) only when
                # no example returns data: add_depot()'s Depot is setup next to penalised_cost()'s number.
                found, tried = _documented(units, ns, pkg, only=only, start=first, objects=False)
                tried_docs += tried
                if bid in checks:
                    outcomes[bid] = "became the operation" if found is not None else (
                        "; ".join(tried) or "it ran and passed its check, but no step returned a result to publish")
                if found is not None:
                    break
            if found is not None:
                break
        for k, (first, path, bid) in enumerate(spans if found is None else []):
            end = spans[k + 1][0] if k + 1 < len(spans) else None
            found, tried = _documented(units, ns, pkg, only=only, start=first, end=end, objects=True)
            tried_docs += tried
            if found is not None:
                if bid in checks:
                    outcomes[bid] = "became the operation"
                break
    finally:
        _restore(undo)
    if found is not None:
        found["path"] = path
        if pkg != real_pkg:
            found["module"], found["wrapper"] = real_pkg, _WRAPPER[0]
    pkg = real_pkg
    import gc
    gc.collect()   # the examples' objects (often a loaded model) before the replay check loads its own

    keys = {_norm(pkg), _norm(repo_name), _norm(repo_name.removeprefix("python-").removeprefix("py"))}
    scored = sorted((_score(n, c, rec, keys, readme) for n, c in cands.items()), key=lambda c: -c["score"])
    ranked = [{"name": c["name"], "score": c["score"], "why": c["reasons"]} for c in scored[:10]]
    # Ready only for a documented use case (an example that runs and returns its documented result through
    # the production path) or an operation the user explicitly chose. Otherwise: ask.
    if found is not None and entry_ignored:
        found["entry_point_ignored"] = entry_ignored
    if not tried_docs:   # nothing got as far as a replay: say what the examples themselves raised
        for u in units:
            if u.get("error") and u["tree"] is not None and (_mentions(u["tree"], ns, pkg) or pkg in ast.unparse(u["tree"])):
                first = ast.unparse(u["tree"]).splitlines()[0][:100]
                tried_docs.append(f"documented example {u['i'] + 1} `{first}` raised {u['error'][:200]}")
    context = _context(scored)
    if not cands and found is None:
        return {"ok": False, "code": "no_callable_function", "tried": tried_docs[:10], "context": context,
                "reason": "The package exposes no public functions or classes with public methods to call"
                          + (" (" + "; ".join(tried_docs[:3]) + ")" if tried_docs else "") + "."}
    generated = [{"example": bid - 2999, "outcome": why[:800]} for bid, why in sorted(outcomes.items())]
    if found is not None:
        found["candidates"], found["context"] = ranked, context
        if generated:
            found["generated"] = generated
        return found
    if not entry:
        pool = [c for c in scored if c["params"] is not None and not c["excluded"]] or \
            [c for c in scored if not c["excluded"]]
        names = [c["name"] for c in pool[:12]]
        operations = []
        for c in pool[:12]:
            try:
                sig = str(_signature(c["fn"], c["kind"] == "method"))
            except (TypeError, ValueError):
                sig = "(...)"
            operations.append({"name": c["name"], "signature": f"{c['name']}{sig}"[:200],
                               "summary": _first_line(c["fn"].__doc__)[:200]})
        why = ("None of the documented examples ran and returned a result Cognex could check"
               + (" (" + "; ".join(tried_docs[-3:] if not any("replaying" in t or "documentation says" in t
                                                               for t in tried_docs) else tried_docs[:3]) + ")"
                  if tried_docs else
                  " (no runnable example that calls the package was found in the README or docstrings)"))
        return {"ok": False, "code": "choose_operation", "candidates": names, "operations": operations,
                "generated": generated,
                "tried": tried_docs[:10], "ranking": ranked, "context": context,
                "reason": (why + ", so Cognex can't tell which operation is intended. Choose one with entry_point: "
                           + ", ".join(names[:10]) + ".")[:1500]}
    if entry:
        chosen = next((c for c in scored if c["name"] == entry or c["attr"] == entry), None)
        if chosen is None:
            return {"ok": False, "code": "entry_point_not_found",
                    "reason": f"'{entry}' isn't a public function or method of the package. Candidates: "
                              + ", ".join(c["name"] for c in scored[:12])}
        if chosen["params"] is None:
            return {"ok": False, "code": "unsupported_input", "reason": f"{chosen['name']}(): {chosen['why']}."}
        tries = [chosen]
    else:
        tries = [c for c in scored if c["params"] is not None][:MAX_TRIES]
        if not tries:
            reasons = "; ".join(f"{c['name']}: {c['why']}" for c in scored[:5])
            return {"ok": False, "code": "unsupported_input",
                    "reason": f"No public function or method has inputs Cognex can express as JSON ({reasons})."[:900]}
    # The best-ranked candidate that actually works through the production path (the others are
    # alternatives; POST /v1/admin/imports/{id}/entry-point saves another choice as configuration).
    failures = []
    for chosen in tries:
        res = _attempt(chosen)
        if res.get("ok"):
            res["path"] = "class_support" if chosen["kind"] == "method" else "chosen_function"
            res["candidates"] = ranked
            return res
        failures.append(res)
    first = failures[0]
    if len(failures) > 1:
        first = {**first, "reason": (first["reason"] + " Also tried: " + "; ".join(
            f["reason"][:160] for f in failures[1:5]))[:1500]}
    return first


def call(payload: dict) -> dict:
    spec = payload["spec"]
    if spec.get("kind") == "workflow":   # a documented use case, replayed with the caller's inputs
        try:
            result = run_workflow(spec, payload["inputs"])
        except InputError as exc:
            return {"ok": False, "error_type": "invalid_input", "error": str(exc)[:500]}
        except MemoryError:
            return {"ok": False, "error_type": "operation_failed", "error": "the operation ran out of memory"}
        except BaseException as exc:  # noqa: BLE001
            return {"ok": False, "error_type": "operation_failed", "error": f"{type(exc).__name__}: {exc}"[:500]}
        if result is None:
            return {"ok": False, "error_type": "operation_failed", "error": "the operation returned nothing"}
        try:
            return {"ok": True, "output": {"result": to_json(result)}}
        except OutputError as exc:
            return {"ok": False, "error_type": "operation_failed", "error": str(exc)}
    try:
        if spec.get("init") is not None:   # a method: build the instance as the README does, then call it
            cls_name, _, method = spec["function"].partition(".")
            cls = _resolve(spec["module"], cls_name)
            fn = getattr(cls(*spec["init"].get("args", []), **_init_kwargs(spec["init"], spec["params"],
                                                                             payload["inputs"])), method)
        else:
            fn = _resolve(spec["module"], spec["function"])
    except InputError as exc:
        return {"ok": False, "error_type": "invalid_input", "error": str(exc)[:500]}
    except BaseException as exc:  # noqa: BLE001
        return {"ok": False, "error_type": "operation_failed",
                "error": f"the imported code couldn't be loaded: {type(exc).__name__}: {exc}"[:500]}
    try:
        result = call_with_plan(fn, spec["params"], payload["inputs"])
    except InputError as exc:
        return {"ok": False, "error_type": "invalid_input", "error": str(exc)[:500]}
    except MemoryError:
        return {"ok": False, "error_type": "operation_failed", "error": "the operation ran out of memory"}
    except BaseException as exc:  # noqa: BLE001
        return {"ok": False, "error_type": "operation_failed", "error": f"{type(exc).__name__}: {exc}"[:500]}
    try:
        return {"ok": True, "output": {"result": to_json(result)}}
    except OutputError as exc:
        return {"ok": False, "error_type": "operation_failed", "error": str(exc)}


def selftest(payload: dict) -> dict:
    import socket
    out: Dict[str, Any] = {"uid": os.getuid() if hasattr(os, "getuid") else None}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(("1.1.1.1", 443))
        out["network_inet"] = "ALLOWED"
        s.close()
    except OSError as exc:
        out["network_inet"] = f"blocked ({type(exc).__name__}: {exc.errno})"
    try:
        socket.getaddrinfo("github.com", 443)
        out["dns"] = "ALLOWED"
    except OSError as exc:
        out["dns"] = f"blocked ({type(exc).__name__})"
    out["env_keys"] = sorted(os.environ)
    try:
        with open("/proc/1/environ", "rb") as fh:
            fh.read(10)
        out["read_pid1_environ"] = "ALLOWED"
    except OSError as exc:
        out["read_pid1_environ"] = f"blocked ({type(exc).__name__})"
    try:
        with open(os.path.join(payload.get("app_dir", "/app"), ".cognex_write_probe"), "w") as fh:
            fh.write("x")
        out["write_app_dir"] = "ALLOWED"
    except OSError as exc:
        out["write_app_dir"] = f"blocked ({type(exc).__name__})"
    try:
        _block = bytearray(payload.get("alloc_bytes", 3 * 1024 ** 3))
        out["alloc_over_limit"] = "ALLOWED"
        del _block
    except MemoryError:
        out["alloc_over_limit"] = "blocked (MemoryError)"
    import shutil
    import subprocess
    runtimes = {}
    for name, argv in (("python", [sys.executable, "--version"]), ("node", [payload.get("node") or "node", "-e",
                       "console.log(process.version)"]), ("cc", ["cc", "--version"]), ("c++", ["c++", "--version"]),
                       ("cmake", ["cmake", "--version"]), ("make", ["make", "--version"])):
        exe = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0])
        if not exe:
            runtimes[name] = "missing"
            continue
        try:
            proc = subprocess.run([exe, *argv[1:]], capture_output=True, timeout=30)
            text = (proc.stdout or proc.stderr).decode("utf-8", "replace").strip().splitlines()
            runtimes[name] = (text[0][:80] if text else "") if proc.returncode == 0 else f"exit {proc.returncode}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            runtimes[name] = f"failed ({type(exc).__name__})"
    out["runtimes"] = runtimes
    try:
        import resource
        out["limits"] = {n: resource.getrlimit(getattr(resource, n))
                         for n in ("RLIMIT_AS", "RLIMIT_CPU", "RLIMIT_NPROC", "RLIMIT_FSIZE", "RLIMIT_NOFILE")}
    except ImportError:
        out["limits"] = None
    return {"ok": True, "probe": out}


# -- configured function operations (a repo configuration, not an adapter) ------------------------------
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def fill(template: Any, inputs: dict) -> Any:
    """Replace "{name}" placeholders with input values: a whole-string "{x}" becomes the value itself
    (any JSON type); "{x}" inside a longer string is interpolated as text. Missing optional inputs
    drop the argument (returns _MISSING)."""
    if isinstance(template, str):
        m = _PLACEHOLDER.fullmatch(template)
        if m:
            return inputs.get(m.group(1), _MISSING)
        return _PLACEHOLDER.sub(lambda mm: str(inputs.get(mm.group(1), "")), template)
    if isinstance(template, list):
        return [v for v in (fill(t, inputs) for t in template) if v is not _MISSING]
    if isinstance(template, dict):
        return {k: v for k, v in ((k, fill(t, inputs)) for k, t in template.items()) if v is not _MISSING}
    return template


_MISSING = object()


def _target(spec: str):
    mod, _, attr = spec.partition(":")
    obj = importlib.import_module(mod)
    for part in [p for p in attr.split(".") if p]:
        obj = getattr(obj, part)
    return obj


def run_chain(spec: dict, inputs: dict) -> Any:
    fn = _target(spec["target"])
    value = fn(*fill(spec.get("positional", []), inputs), **fill(spec.get("args", {}), inputs))
    for step in spec.get("then", []):
        if "attr" in step:
            value = getattr(value, step["attr"])
        if "call" in step:
            value = getattr(value, step["call"])(*fill(step.get("positional", []), inputs),
                                                 **fill(step.get("args", {}), inputs))
    return value


def chain(payload: dict) -> dict:
    """Run (and, with expected, check) a configured Python function operation."""
    spec, inputs = payload["spec"], payload["inputs"]
    try:
        result = run_chain(spec, inputs)
    except InputError as exc:
        return {"ok": False, "error_type": "invalid_input", "code": "test_failed", "error": str(exc)[:500],
                "reason": str(exc)[:500]}
    except MemoryError:
        return {"ok": False, "error_type": "operation_failed", "code": "test_failed",
                "error": "the operation ran out of memory", "reason": "the operation ran out of memory"}
    except BaseException as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"[:500]
        return {"ok": False, "error_type": "operation_failed", "code": "test_failed", "error": msg, "reason": msg}
    if result is None:
        return {"ok": False, "error_type": "operation_failed", "code": "unsupported_output",
                "error": "the operation returned nothing", "reason": "the operation returned nothing"}
    try:
        return {"ok": True, "output": {"result": to_json(result)}}
    except OutputError as exc:
        return {"ok": False, "error_type": "operation_failed", "code": "unsupported_output", "error": str(exc),
                "reason": str(exc)}


# -- build commands --------------------------------------------------------------------------------------
def _tail(path: str, n: int = 4000) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - n))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def exec_steps(payload: dict) -> dict:
    """Run build / fetch commands in order (argv lists, no shell unless the command is a shell)."""
    import subprocess
    import time
    log = os.path.join(payload["scratch"], "build.log")
    env = {**os.environ, **{k: str(v) for k, v in (payload.get("env") or {}).items()}}
    env["HOME"] = env["TMPDIR"] = payload["scratch"]
    deadline = time.monotonic() + float(payload.get("timeout", 1200))
    steps = []
    with open(log, "ab") as fh:
        for step in payload["steps"]:
            argv, cwd = [str(a) for a in step["argv"]], step.get("cwd") or payload["scratch"]
            fh.write(("\n$ " + " ".join(argv) + "\n").encode())
            fh.flush()
            started = time.monotonic()
            try:
                proc = subprocess.run(argv, cwd=cwd, env={**env, **(step.get("env") or {})}, stdout=fh,
                                      stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                      timeout=max(1.0, deadline - time.monotonic()))
                code = proc.returncode
            except FileNotFoundError:
                code = 127
                fh.write(f"command not found: {argv[0]}\n".encode())
            except subprocess.TimeoutExpired:
                code = -9
                fh.write(b"\n[timed out]\n")
            fh.flush()
            steps.append({"argv": argv[:12], "exit_code": code, "seconds": round(time.monotonic() - started, 1)})
            if code != 0 and not step.get("optional"):
                return {"ok": False, "steps": steps, "failed": argv[:12], "exit_code": code, "log_tail": _tail(log)}
    return {"ok": True, "steps": steps, "log_tail": _tail(log, 1500)}


# -- command-line operations ----------------------------------------------------------------------------
_CLI_PLACEHOLDER = re.compile(r"\{(bin|file):([A-Za-z0-9_.+-]+)\}|\{([A-Za-z_][A-Za-z0-9_]*)(\.\.\.)?\}|\{outdir\}")


def _expand_argv(template: List[str], inputs: dict, bins: dict, scratch: str) -> List[str]:
    argv: List[str] = []
    for item in template:
        m = _CLI_PLACEHOLDER.fullmatch(item)
        if m and m.group(1) == "bin":
            if m.group(2) not in bins:
                raise InputError(f"unknown executable '{m.group(2)}'")
            argv += list(bins[m.group(2)])
        elif m and m.group(1) == "file":
            value = inputs.get(m.group(2))
            if value is None:
                continue
            path = os.path.join(scratch, "in", re.sub(r"[^A-Za-z0-9_.-]", "_", m.group(2)))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                if isinstance(value, dict) and "base64" in value:
                    import base64
                    fh.write(base64.b64decode(value["base64"]))
                else:
                    fh.write(str(value).encode("utf-8"))
            argv.append(path)
        elif m and m.group(3):
            value = inputs.get(m.group(3))
            if value is None:
                continue
            if m.group(4):  # {name...}: a list expands to several arguments
                if not isinstance(value, list):
                    raise InputError(f"input '{m.group(3)}' must be a list of strings")
                argv += [str(v) for v in value]
            else:
                argv.append(value if isinstance(value, str) else json.dumps(value))
        else:
            argv.append(item.replace("{outdir}", os.path.join(scratch, "out")))
    return argv


def command(payload: dict) -> dict:
    """Run a command-line operation: argv template + stdin, output from stdout or a file."""
    import subprocess
    spec, inputs, scratch = payload["spec"], payload["inputs"], payload["scratch"]
    os.makedirs(os.path.join(scratch, "out"), exist_ok=True)
    try:
        argv = _expand_argv(spec["argv"], inputs, spec.get("bins", {}), scratch)
    except InputError as exc:
        return {"ok": False, "error_type": "invalid_input", "error": str(exc), "code": "test_failed",
                "reason": str(exc)}
    stdin = fill(spec.get("stdin", ""), inputs) if spec.get("stdin") else None
    if stdin is _MISSING:
        stdin = None
    env = {**os.environ, **(spec.get("env") or {})}
    try:
        proc = subprocess.run(argv, input=(stdin if isinstance(stdin, str) else json.dumps(stdin)).encode()
                              if stdin is not None else b"", capture_output=True, cwd=scratch, env=env,
                              timeout=float(payload.get("timeout", 60)))
    except FileNotFoundError:
        return {"ok": False, "error_type": "operation_failed", "code": "test_failed",
                "error": f"executable not found: {argv[0]}", "reason": f"executable not found: {argv[0]}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error_type": "timeout", "code": "timeout", "error": "the command timed out",
                "reason": "the command timed out"}
    out, err = proc.stdout[:8_000_000], proc.stderr[-4000:].decode("utf-8", "replace")
    if proc.returncode != 0:
        msg = f"the command exited with code {proc.returncode}: {err.strip()[-600:]}"
        return {"ok": False, "error_type": "operation_failed", "code": "test_failed", "error": msg[:900],
                "reason": msg[:900], "exit_code": proc.returncode, "stderr": err[-1500:]}
    mode = spec.get("output", "stdout")
    try:
        if mode == "stdout":
            result: Any = {"stdout": out.decode("utf-8", "replace"), "exit_code": proc.returncode}
        elif mode == "stdout_auto":  # text when it is text, base64 when the program writes binary
            try:
                result = {"stdout": out.decode("utf-8"), "exit_code": proc.returncode}
            except UnicodeDecodeError:
                import base64
                result = {"stdout_base64": base64.b64encode(out).decode(), "bytes": len(out),
                          "exit_code": proc.returncode}
        elif mode == "stdout_json":
            result = {"result": json.loads(out.decode("utf-8"))}
        else:
            kind, _, rel = mode.partition(":")
            path = os.path.join(scratch, "out", rel)
            data = open(path, "rb").read(8_000_000)
            if kind == "file_base64":
                import base64
                result = {"file": rel, "base64": base64.b64encode(data).decode(), "bytes": len(data)}
            else:
                result = {"file": rel, "content": data.decode("utf-8", "replace"), "bytes": len(data)}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error_type": "operation_failed", "code": "unsupported_output",
                "error": f"the output couldn't be read: {exc}"[:500], "reason": f"the output couldn't be read: {exc}"[:500]}
    return {"ok": True, "output": result}


def _shell_blocks(readme: str) -> List[str]:
    blocks = re.findall(r"```(?:sh|bash|shell|console|shell-session|zsh|text|terminal)?[^\n]*\n(.*?)```", readme, re.S)
    blocks += re.findall(r"::\n\n((?:[ \t]+.*\n|\n)+)", readme)
    blocks += re.findall(r"(?m)^\.\. (?:code|code-block|sourcecode)::[^\n]*\n(?:[ \t]+:\w[\w-]*:.*\n)*\n"
                         r"((?:[ \t]+.*\n|[ \t]*\n)+)", readme)
    return blocks[:60]


def _cli_examples(readme: str, bins: List[str]) -> List[dict]:
    """Commands from README shell blocks that call one of the tools, with stdin piped from echo/printf
    and the documented output (lines after a prompted command)."""
    import shlex
    out = []
    for block in _shell_blocks(readme):
        lines = [l.rstrip() for l in block.splitlines()]
        prompted = any(re.match(r"^\s*[$%>]\s", l) for l in lines)
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            i += 1
            m = re.match(r"^[$%>]\s+(.*)$", line)
            if prompted and not m:
                continue
            cmd = (m.group(1) if m else line).strip()
            stdin = None
            pipe = re.match(r"^(echo(?:\s+-n)?|printf)\s+(.+?)\s*\|\s*(.+)$", cmd)
            if pipe:
                try:
                    words = shlex.split(pipe.group(2))
                except ValueError:
                    continue
                text = " ".join(words)
                stdin = text if pipe.group(1) in ("printf", "echo -n") else text + "\n"
                if pipe.group(1) == "printf":
                    stdin = stdin.encode().decode("unicode_escape")
                cmd = pipe.group(3)
            if re.search(r"[|&;<>`]|\$\(", cmd):
                continue
            try:
                words = shlex.split(cmd)
            except ValueError:
                continue
            if not words or words[0] not in bins:
                continue
            expected = []
            if prompted:
                while i < len(lines) and not re.match(r"^\s*[$%>]\s", lines[i]):
                    expected.append(lines[i])
                    i += 1
            exp = "\n".join(expected).strip() or None
            out.append({"bin": words[0], "args": words[1:], "stdin": stdin, "expected": exp})
    return out[:20]


FILTER_SAMPLE = "Hello from Cognex\n"


def _probe_filters(bins: dict, payload: dict, tried: Optional[list] = None) -> Optional[dict]:
    """No documented example: many command-line programs are filters (standard input in, standard
    output out). Run each with sample text and no arguments; the first that answers becomes the
    operation, with binary output (e.g. a compressor) returned as base64."""
    repo = re.sub(r"[^a-z0-9]", "", (payload.get("repo_name") or "").lower())
    order = sorted(bins, key=lambda b: (re.sub(r"[^a-z0-9]", "", b.lower()) != repo, len(b)))
    for name in order[:4]:
        spec = {"argv": [f"{{bin:{name}}}", "{args...}"], "stdin": "{stdin}", "bins": bins, "output": "stdout_auto",
                "env": payload.get("env") or {}}
        inputs = {"args": [], "stdin": FILTER_SAMPLE}
        res = command({"spec": spec, "inputs": inputs, "scratch": payload["scratch"], "timeout": 20})
        out = res.get("output") or {}
        if res.get("ok") and (out.get("stdout") or "").strip() or out.get("stdout_base64"):
            return {"ok": True, "bin": name, "sample_inputs": inputs, "sample_output": out, "expected_checked": False,
                    "filter": True, "output": "stdout_auto"}
        if tried is not None:  # exactly what the program said, so the blocker is visible
            tried.append({"command": f"{name} < {FILTER_SAMPLE.strip()!r}", "exit_code": res.get("exit_code", 0),
                          "stderr": (res.get("stderr") or "")[-600:],
                          "result": res.get("reason") or "exit code 0 but no output"})
    return None


def cli_discover(payload: dict) -> dict:
    """Find a documented command-line example for one of the tools and run it as the sample."""
    bins: dict = payload["bins"]
    examples = _cli_examples(payload.get("readme") or "", list(bins))
    if payload.get("entry_point"):
        examples = [e for e in examples if e["bin"] == payload["entry_point"]]
    examples = [e for e in examples if not (e["args"] and all(a in ("--help", "-h", "--version", "-V", "-v", "help",
                                                                      "version", "--usage") for a in e["args"]))]
    examples.sort(key=lambda e: (e["expected"] is None, e["stdin"] is None, len(e["args"])))
    tried = []
    for ex in examples[:6]:
        spec = {"argv": [f"{{bin:{ex['bin']}}}", "{args...}"], "stdin": "{stdin}", "bins": bins,
                "output": "stdout", "env": payload.get("env") or {}}
        inputs = {"args": ex["args"], **({"stdin": ex["stdin"]} if ex["stdin"] is not None else {})}
        res = command({"spec": spec, "inputs": inputs, "scratch": payload["scratch"], "timeout": 60})
        if not res.get("ok"):
            tried.append(f"{ex['bin']} {' '.join(ex['args'])[:80]}: {res.get('reason', '')[:120]}")
            continue
        stdout = res["output"]["stdout"]
        if ex["expected"] is not None and " ".join(stdout.split()) != " ".join(ex["expected"].split()):
            tried.append(f"{ex['bin']} {' '.join(ex['args'])[:80]}: printed {stdout.strip()[:80]!r}, the README "
                         f"shows {ex['expected'][:80]!r}")
            continue
        if not stdout.strip():
            tried.append(f"{ex['bin']} {' '.join(ex['args'])[:80]}: printed nothing")
            continue
        return {"ok": True, "bin": ex["bin"], "sample_inputs": inputs, "sample_output": res["output"],
                "expected_checked": ex["expected"] is not None, "examples_found": len(examples)}
    if payload.get("entry_point"):   # an explicitly chosen program with no documented example: try it as a filter
        filt = _probe_filters({payload["entry_point"]: bins[payload["entry_point"]]}
                              if payload["entry_point"] in bins else bins, payload, tried)
        if filt is not None:
            return filt
    probes = [t for t in tried if isinstance(t, dict)]
    return {"ok": False, "code": "needs_configuration", "tried": tried[:10], "examples_tried": bool(examples),
            "reason": (("No runnable example of " + ", ".join(sorted(bins)) + " was found in the README"
                        if not examples else "None of the README examples of " + ", ".join(sorted(bins))
                        + " ran as documented: " + "; ".join(str(t) for t in tried[:3] if isinstance(t, str)))
                       + ("; run as a standard-input filter: " + "; ".join(
                           f"{p['command']} exited {p['exit_code']}: {(p['stderr'] or p['result']).strip()[-200:]}"
                           for p in probes[:3]) if probes else ""))[:1200]}


# -- Node.js (JavaScript / TypeScript) ----------------------------------------------------------------
def node(payload: dict) -> dict:
    """Run app/imports/node_runner.mjs (discover / call) under the same lockdown."""
    import subprocess
    runner_js = os.path.join(payload["app_dir"], "app", "imports", "node_runner.mjs")
    flags = ["--max-old-space-size=" + str(payload.get("heap_mb", 1536)), "--disable-warning=ExperimentalWarning"]
    if payload.get("typescript"):
        flags.append("--experimental-strip-types")
    try:
        proc = subprocess.run([payload["node"], *flags, runner_js], input=json.dumps(payload).encode(),
                              capture_output=True, cwd=payload["scratch"], timeout=float(payload.get("timeout", 120)))
    except subprocess.TimeoutExpired:
        return {"ok": False, "error_type": "timeout", "code": "timeout", "error": "timed out", "reason": "timed out"}
    for line in reversed(proc.stdout.decode("utf-8", "replace").splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    tail = proc.stderr.decode("utf-8", "replace")[-800:]
    return {"ok": False, "error_type": "worker_crashed", "code": "sandbox_crashed",
            "error": f"node exited with code {proc.returncode}: {tail}"[:900],
            "reason": f"node exited with code {proc.returncode}: {tail}"[:900]}


def serve(payload: dict) -> dict:
    """Run an imported HTTP service until the parent stops it (seccomp "serve": listen, never connect)."""
    import subprocess
    env = {**os.environ, **{k: str(v) for k, v in (payload.get("env") or {}).items()}}
    env["HOME"] = env["TMPDIR"] = payload["scratch"]
    proc = subprocess.run([str(a) for a in payload["argv"]], cwd=payload.get("cwd") or payload["scratch"], env=env,
                          stdin=subprocess.DEVNULL)
    return {"ok": False, "code": "service_failed", "reason": f"the service exited with code {proc.returncode}"}


MODES = {"discover": discover, "call": call, "selftest": selftest, "chain": chain, "exec": exec_steps, "serve": serve,
         "command": command, "cli_discover": cli_discover, "node": node}

