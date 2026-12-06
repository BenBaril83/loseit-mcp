"""Extracting the GWT type table from Lose It's compiled web app.

The bundle below is trimmed from the live 2026-12-03 permutation: the reader
helpers and the ``RecordedWeight`` deserializer are verbatim, plus a parent
class chain and an enum to cover inheritance and enum detection. Minified
names are then changed wholesale to check that nothing keys off a name.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
import pytest

from loseit_mcp import gwtschema
from loseit_mcp.gwtschema import SchemaExtractionError

# Captured at import, before the suite's autouse fixture stubs it out.
_REAL_ENSURE_CURRENT = gwtschema.ensure_current

WEIGHT = "com.loseit.core.client.model.RecordedWeight/1309383152"
CHILD = "com.loseit.core.client.model.Child/111"
COLOR = "com.loseit.core.client.model.Color/222"

BUNDLE = (
    "var l3v='" + WEIGHT + "',k3v='" + CHILD + "',m3v='" + COLOR + "';\n"
    "function jQ(a,b){var c;YKv[c=++ZKv]=jQ;DKv(a==null||iQ(a,b));ZKv=c-1;return a}\n"
    "function TEd(a){var b,c,d,e,f,g;YKv[g=++ZKv]=TEd;b=a.b[--a.a];if(b<0){f=hm(a.e,-(b+1));"
    "ZKv=g-1;return f}c=$Ed(a,b);f=(d=0,e=Mud(a.c,a,c),e);ZKv=g-1;return f}\n"
    "function $Ed(a,b){var c;YKv[c=++ZKv]=$Ed;ZKv=c-1;return a>0?b.d[a-1]:null}\n"
    "function aFd(a){var b,c;YKv[c=++ZKv]=aFd;b=!!a.b[--a.a];ZKv=c-1;return b}\n"
    "function bFd(a){var b,c;YKv[c=++ZKv]=bFd;b=Number(a.b[--a.a]);ZKv=c-1;return b}\n"
    "function dFd(b){var a=b.b[--b.a],c,d;YKv[d=++ZKv]=dFd;c=REd(a);ZKv=d-1;return c}\n"
    # RecordedWeight: object, boolean, long, double.
    "function s4g(a,b){var c;YKv[c=++ZKv]=s4g;v4g(b,jQ(TEd(a),52));w4g(b,aFd(a));"
    "x4g(b,dFd(a));y4g(b,bFd(a));ZKv=c-1}\n"
    "function t4g(a){var b,c;YKv[c=++ZKv]=t4g;b=new n4g;ZKv=c-1;return b}\n"
    # Parent reads a string; child calls the parent first, then reads a raw int.
    "function p1(a,b){var c;YKv[c=++ZKv]=p1;q1(b,$Ed(a,a.b[--a.a]));ZKv=c-1}\n"
    "function c1(a,b){var c;YKv[c=++ZKv]=c1;p1(a,b);r1(b,a.b[--a.a]);ZKv=c-1}\n"
    "function i1(a){var b,c;YKv[c=++ZKv]=i1;b=new C1;ZKv=c-1;return b}\n"
    # Enum: instantiate pops the ordinal and indexes the values array.
    "function e1(a,b){var c;YKv[c=++ZKv]=e1;ZKv=c-1}\n"
    "function f1(a){var b,c;YKv[c=++ZKv]=f1;b=a.b[--a.a];c=g1();return c[b]}\n"
    "function acr(){var a,b;a=[];a[l3v]=[t4g,s4g,u4g];a[k3v]=[i1,c1];a[m3v]=[f1,e1];"
    "return a}\n"
)

EXPECTED = {
    WEIGHT: {"fields": ["OBJECT", "BOOLEAN", "LONG", "DOUBLE"], "is_enum": False},
    CHILD: {"fields": ["STRING", "RAW"], "is_enum": False},
    COLOR: {"fields": [], "is_enum": True},
}


def _rename(js: str) -> str:
    """Give every minified helper a different name, as a new build would."""
    mapping = {
        "jQ": "Qz", "TEd": "Kx9", "$Ed": "_q2", "aFd": "B7", "bFd": "C7",
        "dFd": "D7", "REd": "R7", "iQ": "I7", "DKv": "Dv", "YKv": "Y9", "ZKv": "Z9",
        "s4g": "S8", "t4g": "T8",
    }
    pattern = re.compile(
        r"(?<![\w$])(" + "|".join(re.escape(k) for k in mapping) + r")(?![\w$])"
    )
    return pattern.sub(lambda m: mapping[m.group(1)], js)


class TestExtraction:
    def test_reads_field_kinds_parents_and_enums(self) -> None:
        assert gwtschema.extract_schemas(BUNDLE) == EXPECTED

    def test_does_not_depend_on_minified_names(self) -> None:
        assert gwtschema.extract_schemas(_rename(BUNDLE)) == EXPECTED

    def test_a_bundle_without_the_reader_is_an_error(self) -> None:
        with pytest.raises(SchemaExtractionError, match="read helpers"):
            gwtschema.extract_schemas(BUNDLE.replace("Number(", "parseFloat("))

    def test_fragments_are_unwrapped(self) -> None:
        wrapped = '$wnd.web.runAsyncCallback3("function x(){return \\"q\\"}\\n");'
        assert gwtschema.unwrap_fragment(wrapped) == 'function x(){return "q"}\n'


def test_fetch_joins_main_bundle_and_fragments() -> None:
    files = {
        "/web/ABC.cache.js": "MAIN",
        "/web/deferredjs/ABC/1.cache.js": '$wnd.web.runAsyncCallback1("ONE");',
        "/web/deferredjs/ABC/2.cache.js": '$wnd.web.runAsyncCallback2("TWO");',
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = files.get(request.url.path)
        return httpx.Response(200, text=body) if body else httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        js = gwtschema.fetch_bundle("https://cdn.example/web/", "ABC", client=client)
    assert js == "MAIN\nONE\nTWO"


class TestInstall:
    @pytest.fixture(autouse=True)
    def _isolated_catalog(self, monkeypatch: Any) -> None:
        from lose_it.core import _decoder

        catalog = _decoder._catalog()
        monkeypatch.setattr(catalog, "schemas", dict(catalog.schemas))
        gwtschema.reset()

    def test_adds_only_unknown_types(self) -> None:
        from lose_it.core import _decoder

        catalog = _decoder._catalog()
        before = catalog.schemas[WEIGHT]
        added = gwtschema.install({**EXPECTED, WEIGHT: {"fields": [], "is_enum": True}})
        assert added == 2
        assert catalog.schemas[WEIGHT] is before, "an existing type was replaced"
        assert catalog.schemas[CHILD].fields == ["STRING", "RAW"]

    def test_the_decoder_reads_a_newly_added_type(self) -> None:
        from lose_it.core._decoder import decode_response

        # One Child object. Tokens are read from the end: type ref 1 (the
        # Child FQCN), then string ref 2 for the parent's field, then raw 7.
        response = '//OK[7,2,1,["' + CHILD + '","hello"],0,7]'
        assert decode_response(response).get("__partial__")
        gwtschema.install(EXPECTED)
        decoded = decode_response(response)
        assert not decoded.get("__partial__")
        assert decoded["__type__"] == CHILD

    def test_ensure_current_runs_once_and_never_raises(self, monkeypatch: Any) -> None:
        calls: list[str] = []

        def broken(base_url: str, strong_name: str, **_: Any) -> str:
            calls.append(strong_name)
            raise httpx.ConnectError("down")

        monkeypatch.setattr(gwtschema, "fetch_bundle", broken)
        _REAL_ENSURE_CURRENT("https://cdn.example/web/", "ABC")
        _REAL_ENSURE_CURRENT("https://cdn.example/web/", "ABC")
        assert calls == ["ABC"]
