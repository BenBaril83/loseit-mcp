"""Keep the SDK's GWT type table in step with Lose It's live web build.

The SDK decodes GWT-RPC responses with a table of every serializable type:
for each ``fqcn/signature`` key, the order and kind of its fields. The
signature is a hash of the class's shape, so when Lose It changes a class (for
example, it added a field to ``GoalsSummary`` in the 2026-12-03 build) the new
key is missing from the bundled table. The decoder then stops at the first such
object. Reads that need everything after it, like weight history, fail.

This module rebuilds the table from the same compiled JavaScript the browser
runs, and adds whatever the bundled table lacks. Adding never replaces: keys
include the signature, so a type the SDK already knows keeps its entry.

Adapted from ``tools/extract_gwt_schemas.py`` in phitoduck/lose-it
(MIT License, Copyright (c) 2026 phitoduck). That tool finds the GWT read
helpers by their minified names, which change with every build; here they
are found by the shape of their bodies instead, so extraction keeps working
across deploys.
"""

from __future__ import annotations

import codecs
import logging
import re
import threading
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Fragment numbers are probed upward from 1 until one is missing.
_MAX_FRAGMENTS = 40
_TIMEOUT = 30.0

_IDENT = r"[A-Za-z_$][\w$]*"
_FUNCTION = re.compile(rf"function ({_IDENT})\(([^)]*)\)\s*\{{")

# Bodies of GWT's ClientSerializationStreamReader helpers. Names change per
# build; these shapes come from fixed compiler templates.
_PRIMITIVE_SHAPES = {
    "cast_assert": re.compile(rf"\(a==null\|\|{_IDENT}\(a,b\)\)"),
    "read_object": re.compile(r"\(a\.c,a,c\)"),
    "read_string": re.compile(r"return a>0\?b\.d\[a-1\]:null"),
    "read_boolean": re.compile(r"b=!!a\.b\[--a\.a\]"),
    "read_double": re.compile(r"b=Number\(a\.b\[--a\.a\]\)"),
}
# The long reader takes its argument as ``b`` and pops the token first:
# ``function dFd(b){var a=b.b[--b.a],c,d;...c=REd(a);...return c}``.
_LONG_READER = re.compile(
    rf"function ({_IDENT})\(b\)\{{var a=b\.b\[--b\.a\][^}}]*?c=({_IDENT})\(a\);"
)

_CLASS_CONSTANT = re.compile(
    r"(?<![\w$])([A-Za-z_$][\w$]*)\s*=\s*"
    r"'((?:com\.loseit|com\.google|java\.|javax\.|\[(?:com\.loseit|com\.google|java\.|L))"
    r"[^']+/\d+)'"
)
_SERIALIZER_ENTRY = re.compile(
    r"(?<![\w$])a\[([A-Za-z_$][\w$]*)\]\s*=\s*"
    r"\[([\w$]+)\s*,\s*([\w$]+)(?:\s*,\s*([\w$]+))?\]"
)
_ENUM_INSTANTIATE = re.compile(
    r"=\s*a\.b\[--a\.a\]\s*;[\s\S]*return\s+[A-Za-z_][\w$]*\s*\[\s*[a-z]\s*\]"
)
_FRAGMENT_WRAPPER = re.compile(
    r"\$wnd\.web\.runAsyncCallback\d+\([\"'](.*)[\"']\)\s*;?\s*$", re.DOTALL
)


class SchemaExtractionError(RuntimeError):
    """The live bundle could not be turned into a type table."""


# ── Parsing ──────────────────────────────────────────────────────────────


class _Functions:
    """Index of every ``function NAME(...){...}`` body in a bundle."""

    def __init__(self, js: str):
        self._js = js
        self._spans: dict[str, tuple[int, int]] = {}
        for header in _FUNCTION.finditer(js):
            self._spans.setdefault(header.group(1), (header.start(), header.end()))

    def body(self, name: str) -> str | None:
        """The function's inner body, or ``None`` if it is not defined."""
        span = self._spans.get(name)
        if span is None:
            return None
        js, depth, i = self._js, 1, span[1]
        while i < len(js) and depth:
            c = js[i]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            i += 1
        return js[span[1] : i - 1]

    def names(self) -> list[str]:
        return list(self._spans)


def find_primitives(js: str, functions: _Functions | None = None) -> dict[str, str]:
    """Names of the stream reader's helpers in this build."""
    functions = functions or _Functions(js)
    found: dict[str, str] = {}
    for name in functions.names():
        body = functions.body(name) or ""
        for kind, shape in _PRIMITIVE_SHAPES.items():
            if kind not in found and shape.search(body):
                found[kind] = name
    long_match = _LONG_READER.search(js)
    if long_match:
        found["read_long"] = long_match.group(1)
    missing = sorted((set(_PRIMITIVE_SHAPES) | {"read_long"}) - set(found))
    if missing:
        raise SchemaExtractionError(f"could not locate GWT read helpers: {missing}")
    return found


def _field_kinds(
    body: str,
    primitives: dict[str, str],
    functions: _Functions,
    chain: dict[str, list[str]],
    depth: int = 0,
) -> list[str]:
    """The sequence of field kinds a deserializer body reads."""
    esc = {k: re.escape(v) for k, v in primitives.items()}
    cast_obj = re.compile(rf"(?<![\w$]){esc['cast_assert']}\(\s*{esc['read_object']}\(a\)\s*,")
    bare_obj = re.compile(rf"(?<![\w$]){esc['read_object']}\(a\)")
    string = re.compile(rf"(?<![\w$]){esc['read_string']}\(a,\s*a\.b\[--a\.a\]\)")
    boolean = re.compile(rf"(?<![\w$]){esc['read_boolean']}\(a\)")
    double = re.compile(rf"(?<![\w$]){esc['read_double']}\(a\)")
    long_ = re.compile(rf"(?<![\w$]){esc['read_long']}\(a\)")
    raw = re.compile(r"a\.b\[--a\.a\]")
    super_call = re.compile(rf"^({_IDENT})\(a\s*,\s*b\)$")

    fields: list[str] = []
    for stmt in (s.strip() for s in body.split(";")):
        if not stmt or stmt.startswith("var "):
            continue
        sm = super_call.match(stmt)
        if sm:
            parent = sm.group(1)
            if parent not in chain and depth < 32:
                parent_body = functions.body(parent)
                chain[parent] = (
                    _field_kinds(parent_body, primitives, functions, chain, depth + 1)
                    if parent_body is not None
                    else []
                )
            fields.extend(chain.get(parent, []))
            continue
        # GWT's call-stack bookkeeping (``YKv[c=++ZKv]=f``, ``ZKv=c-1``) reads
        # nothing; it matches none of the patterns below.
        if cast_obj.search(stmt) or bare_obj.search(stmt):
            fields.append("OBJECT")
        elif string.search(stmt):
            fields.append("STRING")
        elif boolean.search(stmt):
            fields.append("BOOLEAN")
        elif double.search(stmt):
            fields.append("DOUBLE")
        elif long_.search(stmt):
            fields.append("LONG")
        elif raw.search(stmt):
            fields.append("RAW")
    return fields


def extract_schemas(js: str) -> dict[str, dict[str, Any]]:
    """``{fqcn/signature: {"fields": [...], "is_enum": bool}}`` for a bundle."""
    js = js.replace("\\n", "\n")
    functions = _Functions(js)
    primitives = find_primitives(js, functions)
    constants = dict(_CLASS_CONSTANT.findall(js))
    table = {m.group(1): (m.group(2), m.group(3)) for m in _SERIALIZER_ENTRY.finditer(js)}

    chain: dict[str, list[str]] = {}
    schemas: dict[str, dict[str, Any]] = {}
    for var, fqcn in constants.items():
        entry = table.get(var)
        if entry is None:
            continue
        instantiate, deserialize = entry
        body = functions.body(deserialize)
        if body is None:
            continue
        inst_body = functions.body(instantiate) or ""
        schemas[fqcn] = {
            "fields": _field_kinds(body, primitives, functions, chain),
            "is_enum": bool(_ENUM_INSTANTIATE.search(inst_body)),
        }
    if not schemas:
        raise SchemaExtractionError("no serializer table entries found in the bundle")
    return schemas


def unwrap_fragment(text: str) -> str | None:
    """The JavaScript inside a ``runAsyncCallbackN("...")`` fragment."""
    m = _FRAGMENT_WRAPPER.match(text.strip())
    if not m:
        return None
    return codecs.decode(m.group(1), "unicode_escape")


# ── Fetching ─────────────────────────────────────────────────────────────


def fetch_bundle(
    base_url: str, strong_name: str, *, client: httpx.Client | None = None
) -> str:
    """The permutation's main script and every deferred fragment, joined."""
    base = base_url if base_url.endswith("/") else base_url + "/"
    owned = client is None
    http = client or httpx.Client(timeout=_TIMEOUT, follow_redirects=True)
    try:
        main = http.get(f"{base}{strong_name}.cache.js")
        main.raise_for_status()
        parts = [main.text]
        for n in range(1, _MAX_FRAGMENTS + 1):
            resp = http.get(f"{base}deferredjs/{strong_name}/{n}.cache.js")
            if resp.status_code == 404:
                break
            resp.raise_for_status()
            inner = unwrap_fragment(resp.text)
            if inner is not None:
                parts.append(inner)
        return "\n".join(parts)
    finally:
        if owned:
            http.close()


# ── Installing into the SDK decoder ──────────────────────────────────────


@dataclass
class _State:
    lock: threading.Lock = field(default_factory=threading.Lock)
    installed: set[str] = field(default_factory=set)  # strong names merged


_state = _State()


def install(schemas: dict[str, dict[str, Any]]) -> int:
    """Add ``schemas`` the SDK decoder does not know. Returns how many."""
    from lose_it.core import _decoder

    catalog = _decoder._catalog()
    added = 0
    for fqcn, info in schemas.items():
        if fqcn in catalog.schemas:
            continue
        catalog.schemas[fqcn] = _decoder._Schema(
            fqcn=fqcn, fields=list(info["fields"]), is_enum=bool(info["is_enum"])
        )
        added += 1
    return added


def ensure_current(base_url: str, strong_name: str) -> None:
    """Make sure the decoder knows the types of build ``strong_name``. Never raises.

    Runs once per strong name per process. If extraction fails, the bundled
    table stays in use: most calls still decode, and the failure is logged.
    """
    with _state.lock:
        if strong_name in _state.installed:
            return
        _state.installed.add(strong_name)
        try:
            schemas = extract_schemas(fetch_bundle(base_url, strong_name))
            added = install(schemas)
        except Exception as exc:  # noqa: BLE001 - logged; bundled table still works
            logger.warning(
                "could not update GWT type table for build %s: %s: %s",
                strong_name,
                type(exc).__name__,
                str(exc)[:200],
            )
            return
    logger.info(
        "GWT type table for build %s: %d types, %d new to the SDK",
        strong_name,
        len(schemas),
        added,
    )


def reset() -> None:
    """Forget which builds were installed. For tests."""
    with _state.lock:
        _state.installed.clear()
