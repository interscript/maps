#!/usr/bin/env python
"""Fuzz driver (py leg).

Usage: python3 driver-py.py <case.isc> <inputs-json>
Prints a single JSON line: {"runtime": "py", "parse": {...}, "exec": [...]}.

Parse leg: the wasm engine's load of the case source
(`interscript.wasm.WasmEngine.load_map`) — the package's default engine
since interscript-py#63. The host regexp executor it replaced (the old
`interscript.isc.isc_to_tree` + `interscript.engine.Engine` pair) is
removed, so the driver follows the package. The case source is read as
bytes and decoded with errors="replace" so invalid UTF-8 is normalized to
U+FFFD exactly like the other legs.

Buckets come from the engine's own message vocabulary, the same one the rs
and ts legs report: `parse failed` → PARSE, `unsupported` → UNSUPPORTED,
an unresolved dependency → LOAD, `map logic error` → LOGIC. A case that
needs a dependency the engine was not given reports LOAD on the parse leg
(the wasm engine loads a closure, not a lone source).
"""

import json
import os
import sys

sys.path.insert(
    0,
    os.environ.get("PY_SRC")
    or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "interscript-py", "src"),
)

from interscript.wasm import WasmEngine, WasmEngineError, WasmInvalidArgumentError  # noqa: E402

CRASH_CLASSES = (
    AttributeError,
    KeyError,
    IndexError,
    RecursionError,
    TypeError,
    RuntimeError,
    NotImplementedError,
    ZeroDivisionError,
    ValueError,  # non-Isc ValueErrors leak internal state (e.g. int() errors)
)


def bucket(e: BaseException) -> str:
    if isinstance(e, WasmInvalidArgumentError):
        return "CRASH"  # a host bug: the engine was called with an invalid argument
    if isinstance(e, WasmEngineError):
        message = str(e)
        if "parse failed" in message:
            return "PARSE"
        if "unsupported" in message:
            return "UNSUPPORTED"
        if "dependency" in message or "not loaded" in message or "unknown map" in message:
            return "LOAD"
        if "map logic error" in message:
            return "LOGIC"
        return "OTHER"
    if isinstance(e, FileNotFoundError):
        return "LOAD"
    if isinstance(e, CRASH_CLASSES):
        return "CRASH"
    return "OTHER"


def shape(e: BaseException) -> dict:
    msg = str(e).splitlines()[0] if str(e) else ""
    return {
        "status": "ERR",
        "class": type(e).__name__,
        "bucket": bucket(e),
        "message": msg[:200],
    }


def main() -> int:
    case_file = sys.argv[1]
    inputs = json.loads(sys.argv[2] if len(sys.argv) > 2 else "[]")
    result = {"runtime": "py", "exec": []}

    with open(case_file, "rb") as f:
        raw = f.read()
    src = raw.decode("utf-8", errors="replace")

    name = os.path.basename(case_file)
    try:
        with WasmEngine() as engine:
            engine.load_map(name, src)
            result["parse"] = {"status": "OK"}
            for input_text in inputs:
                try:
                    result["exec"].append({"input": input_text, "status": "OK", "output": engine.transliterate(name, input_text)})
                except Exception as e:  # every failure shape is data here
                    result["exec"].append({"input": input_text, **shape(e)})
    except Exception as e:  # noqa: BLE001
        result["parse"] = shape(e)

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
