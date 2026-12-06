"""Runtime discovery of the Lose It web build's GWT identifiers.

The fixtures below are trimmed from the real files Lose It served for the build
deployed 2026-12-03, keeping the structure the parser relies on.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import httpx
import pytest
from lose_it.core._http import LoseItError

from loseit_mcp import gwtbuild
from loseit_mcp.gwtbuild import BuildDiscoveryError, GwtBuild

# Captured at import, before the suite's autouse fixture stubs it out.
_REAL_DISCOVER = gwtbuild.discover

BASE = "https://cdn.example/web/"
SAFARI = "D3C6C7050454B0059E6587FD8954F664"
GECKO = "6403C221D3F400F4787F547198F74DE7"
SERVICE_POLICY = "B7ED479EB29C6F7AB872EB4EF5BA67E9"
LOGGING_POLICY = "9AB6A9ABEA1CB0CAC3CEB3A9F185574E"

BOOTSTRAP = (
    "function web(){var Lb='locale',Mb='default',Wb='user.agent',Xb='webkit',"
    "Yb='safari',_b='ie10',ec='gecko',fc='gecko1_8',jc='en',kc=':1',"
    f"ic='{GECKO}',rc='6418BE1C9FEFB7E2B488B5D48945CB52',uc='{SAFARI}',"
    "wc='.cache.js';"
    "try{k([Mb,fc],ic);k([jc,fc],ic+kc);k([Mb,_b],rc);k([jc,_b],rc+kc);"
    "k([Mb,Yb],uc);k([jc,Yb],uc+kc);o=i[n(Lb)][n(Wb)]}catch(a){}}"
)

PERMUTATION = (
    "function Hud(){var a;YKv[a=++ZKv]=Hud;Fud();"
    f"Bud.call(this,Vh(),'remote_logging','{LOGGING_POLICY}',Eud);ZKv=a-1}}\n"
    "I5g('E7EAD450DB4740A39BEE6027B96EF723');\n"
    "function Xbr(){var a;YKv[a=++ZKv]=Xbr;d9q();"
    f"Bud.call(this,Vh(),null,'{SERVICE_POLICY}',c9q);ZKv=a-1}}\n"
)

SERVICE_MANIFEST = (
    "@FinalFields, false\n"
    "com.loseit.core.client.service.ServiceRequestToken, false, false, true, true, "
    "com.loseit.core.client.service.ServiceRequestToken/1076571655, 1076571655\n"
)
LOGGING_MANIFEST = "@FinalFields, false\njava.util.logging.LogRecord, true\n"


def _site(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    files: dict[str, Any] = {
        "web.nocache.js": BOOTSTRAP,
        f"{SAFARI}.cache.js": PERMUTATION,
        f"{LOGGING_POLICY}.gwt.rpc": LOGGING_MANIFEST,
        f"{SERVICE_POLICY}.gwt.rpc": SERVICE_MANIFEST,
    }
    files.update(overrides or {})
    return files


def _client(files: dict[str, Any], hits: list[str] | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if hits is not None:
            hits.append(name)
        body = files.get(name)
        if body is None:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, text=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def real_discover(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Undo the suite-wide offline stub so discovery code actually runs."""
    monkeypatch.setattr(gwtbuild, "discover", _REAL_DISCOVER)
    return _REAL_DISCOVER


class TestParsing:
    def test_picks_the_safari_permutation(self) -> None:
        assert gwtbuild.parse_strong_name(BOOTSTRAP) == SAFARI

    def test_other_user_agents_can_be_selected(self) -> None:
        assert gwtbuild.parse_strong_name(BOOTSTRAP, "gecko1_8") == GECKO

    def test_missing_permutation_is_an_error(self) -> None:
        with pytest.raises(BuildDiscoveryError, match="safari"):
            gwtbuild.parse_strong_name(BOOTSTRAP.replace("'safari'", "'chrome'"))

    def test_proxy_policies_are_found_in_order_without_unrelated_hex(self) -> None:
        assert gwtbuild.policy_candidates(PERMUTATION) == [LOGGING_POLICY, SERVICE_POLICY]


class TestDiscover:
    def test_finds_the_service_policy_not_the_logging_one(self) -> None:
        with _client(_site()) as client:
            build = _REAL_DISCOVER(BASE, client=client)
        assert build == GwtBuild(SAFARI, SERVICE_POLICY, source="discovered")

    def test_skips_a_candidate_whose_manifest_is_missing(self) -> None:
        files = _site()
        del files[f"{LOGGING_POLICY}.gwt.rpc"]
        with _client(files) as client:
            assert _REAL_DISCOVER(BASE, client=client).policy_hash == SERVICE_POLICY

    def test_no_matching_manifest_is_an_error(self) -> None:
        files = _site()
        del files[f"{SERVICE_POLICY}.gwt.rpc"]
        with _client(files) as client, pytest.raises(BuildDiscoveryError, match="belong"):
            _REAL_DISCOVER(BASE, client=client)

    def test_a_missing_permutation_file_raises(self) -> None:
        files = _site()
        del files[f"{SAFARI}.cache.js"]
        with _client(files) as client, pytest.raises(httpx.HTTPStatusError):
            _REAL_DISCOVER(BASE, client=client)


class TestCache:
    def test_discovers_once_then_serves_from_cache(self, monkeypatch: Any) -> None:
        calls: list[str] = []

        def fake(base_url: str, **_: Any) -> GwtBuild:
            calls.append(base_url)
            return GwtBuild(SAFARI, SERVICE_POLICY)

        monkeypatch.setattr(gwtbuild, "discover", fake)
        assert gwtbuild.current(BASE).strong_name == SAFARI
        assert gwtbuild.current(BASE).strong_name == SAFARI
        assert calls == [BASE]

    def test_failure_falls_back_to_defaults(self, monkeypatch: Any) -> None:
        def broken(base_url: str, **_: Any) -> GwtBuild:
            raise httpx.ConnectError("down")

        monkeypatch.setattr(gwtbuild, "discover", broken)
        assert gwtbuild.current(BASE) == gwtbuild.DEFAULT_BUILD

    def test_failure_after_success_keeps_the_last_good_build(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(gwtbuild, "discover", lambda b, **_: GwtBuild("A" * 32, "B" * 32))
        gwtbuild.current(BASE)

        def broken(base_url: str, **_: Any) -> GwtBuild:
            raise httpx.ConnectError("down")

        monkeypatch.setattr(gwtbuild, "discover", broken)
        monkeypatch.setattr(gwtbuild, "TTL_SECONDS", 0)
        build = gwtbuild.current(BASE)
        assert (build.strong_name, build.policy_hash) == ("A" * 32, "B" * 32)
        assert build.source == "fallback"

    def test_refresh_is_rate_limited(self, monkeypatch: Any) -> None:
        calls: list[str] = []

        def fake(base_url: str, **_: Any) -> GwtBuild:
            calls.append(base_url)
            return GwtBuild(SAFARI, SERVICE_POLICY)

        monkeypatch.setattr(gwtbuild, "discover", fake)
        gwtbuild.current(BASE)
        # Within the cooldown: the answer from moments ago stands.
        assert gwtbuild.refresh(BASE) == GwtBuild(SAFARI, SERVICE_POLICY)
        assert len(calls) == 1
        monkeypatch.setattr(gwtbuild, "REFRESH_COOLDOWN_SECONDS", 0)
        gwtbuild.refresh(BASE)
        assert len(calls) == 2


# ── Service integration ─────────────────────────────────────────────────

STALE = GwtBuild("1" * 32, "2" * 32)
FRESH = GwtBuild(SAFARI, SERVICE_POLICY)
MISMATCH = LoseItError(
    "GWT error: com.google.gwt.user.client.rpc.IncompatibleRemoteServiceException/3936916533"
)


def _service(settings: Any, session: Any, monkeypatch: Any, live: list[GwtBuild]) -> Any:
    """A service whose 'live site' serves ``live[0]``; mutate it to redeploy."""
    from loseit_mcp.service import LoseItService

    monkeypatch.setattr(gwtbuild, "discover", lambda b, **_: live[0])
    monkeypatch.setattr(gwtbuild, "REFRESH_COOLDOWN_SECONDS", 0)
    svc = LoseItService(settings)
    svc._session = session
    return svc


def _ids(svc: Any) -> tuple[str, str]:
    config = svc.client.http.config
    return config.strong_name, config.policy_hash


class TestServiceTracksTheBuild:
    def test_client_uses_the_discovered_build(self, settings: Any, session: Any, monkeypatch: Any) -> None:
        svc = _service(settings, session, monkeypatch, [FRESH])
        assert _ids(svc) == (SAFARI, SERVICE_POLICY)
        assert svc.gwt_build()["source"] == "discovered"

    def test_configured_values_win(self, settings: Any, session: Any, monkeypatch: Any) -> None:
        pinned = dataclasses.replace(settings, strong_name="S" * 32, policy_hash="P" * 32)
        svc = _service(pinned, session, monkeypatch, [FRESH])
        assert _ids(svc) == ("S" * 32, "P" * 32)
        assert svc.gwt_build()["source"] == "configured"

    def test_a_redeploy_is_picked_up_and_the_write_retried(
        self, settings: Any, session: Any, monkeypatch: Any
    ) -> None:
        live = [STALE]
        svc = _service(settings, session, monkeypatch, live)
        assert _ids(svc) == (STALE.strong_name, STALE.policy_hash)
        live[0] = FRESH  # Lose It deploys

        seen: list[tuple[str, str]] = []

        def call() -> str:
            seen.append(_ids(svc))
            if seen[-1] != (SAFARI, SERVICE_POLICY):
                raise MISMATCH
            return "ok"

        assert svc._retrying(call) == "ok"
        assert seen == [(STALE.strong_name, STALE.policy_hash), (SAFARI, SERVICE_POLICY)]

    def test_a_redeploy_is_picked_up_on_reads(self, settings: Any, session: Any, monkeypatch: Any) -> None:
        live = [STALE]
        svc = _service(settings, session, monkeypatch, live)
        assert _ids(svc) == (STALE.strong_name, STALE.policy_hash)
        live[0] = FRESH

        def call() -> tuple[str, str]:
            if _ids(svc) != (SAFARI, SERVICE_POLICY):
                raise MISMATCH
            return _ids(svc)

        assert svc._reading(call) == (SAFARI, SERVICE_POLICY)

    def test_no_retry_when_the_build_has_not_changed(
        self, settings: Any, session: Any, monkeypatch: Any
    ) -> None:
        svc = _service(settings, session, monkeypatch, [FRESH])
        attempts: list[int] = []

        def call() -> None:
            svc.client  # noqa: B018 - a real call always goes through the client
            attempts.append(1)
            raise MISMATCH

        with pytest.raises(LoseItError):
            svc._retrying(call)
        with pytest.raises(LoseItError):
            svc._reading(call)
        assert len(attempts) == 2

    def test_pinned_values_are_never_replaced(
        self, settings: Any, session: Any, monkeypatch: Any
    ) -> None:
        pinned = dataclasses.replace(settings, strong_name="S" * 32, policy_hash="P" * 32)
        svc = _service(pinned, session, monkeypatch, [FRESH])
        with pytest.raises(LoseItError):
            svc._retrying(lambda: (_ for _ in ()).throw(MISMATCH))
        assert _ids(svc) == ("S" * 32, "P" * 32)


def test_real_discover_is_wired_through_current(real_discover: Any, monkeypatch: Any) -> None:
    """``current`` calls the module-level ``discover``, so the real one runs here."""
    client = _client(_site())
    monkeypatch.setattr(gwtbuild.httpx, "Client", lambda **_: client)
    assert gwtbuild.current(BASE) == GwtBuild(SAFARI, SERVICE_POLICY, source="discovered")
