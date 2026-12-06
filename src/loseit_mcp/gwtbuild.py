"""Discover the Lose It! web build's GWT identifiers at runtime.

Every GWT-RPC call carries two values that change whenever Lose It deploys a
new web build:

- the **strong name** (the ``x-gwt-permutation`` header), which says which
  compiled permutation of the app is talking, and
- the **policy hash** (string #2 of every envelope), which names the
  serialization policy the server should apply to the request.

The server rejects a stale pair with ``IncompatibleRemoteServiceException``. So
instead of hardcoding them, this module reads them from the same public,
unauthenticated files a browser loads:

1. ``<base>web.nocache.js`` is the GWT bootstrap. It holds a table mapping
   (locale, user.agent) to a permutation strong name. We take the ``safari``
   permutation, which is what WebKit and Chromium browsers load.
2. ``<base><strong>.cache.js`` is that permutation's compiled code. Each RPC
   proxy is built as ``Base.call(this, moduleBase, path, '<POLICY>', ...)``,
   so every 32-hex literal in that position is a candidate policy hash.
3. ``<base><POLICY>.gwt.rpc`` is the policy file itself. The one that whitelists
   ``LoseItRemoteService``'s request token belongs to the service we call, and
   that check holds even if the minified names change.

Results are cached per process. Lookup failures never break a request: we fall
back to the last values that worked, then to the built-in defaults.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import asdict, dataclass

import httpx

from .config import DEFAULT_BASE_URL, DEFAULT_POLICY_HASH, DEFAULT_STRONG_NAME

logger = logging.getLogger(__name__)

MODULE_SCRIPT = "web.nocache.js"

# The permutation our requests should identify as. Lose It's own web client
# runs this one in every Chromium and WebKit browser.
USER_AGENT_PERMUTATION = "safari"

# A type that only LoseItRemoteService's policy whitelists. The remote-logging
# service's policy file lacks it, so this tells the two apart.
SERVICE_MARKER = "com.loseit.core.client.service.ServiceRequestToken"

# How long a discovered build is trusted before it is re-checked. A redeploy
# between checks is still caught at once: the first rejected call forces a
# refresh (see ``refresh``).
TTL_SECONDS = 6 * 3600

# Minimum gap between forced refreshes. A broken deploy on their side should
# not turn every failing request into three more downloads.
REFRESH_COOLDOWN_SECONDS = 60

_TIMEOUT = 15.0

_HEX32 = re.compile(r"^[0-9A-F]{32}$")
_STRING_VAR = re.compile(r"([A-Za-z_$][\w$]*)='((?:[^'\\]|\\.)*)'")
# Permutation registrations in the bootstrap look like ``k([Mb,Yb],uc)``:
# the property values (locale, user.agent), then the strong name.
_PERMUTATION = re.compile(r"[A-Za-z_$][\w$]*\(\[([\w$]+(?:,[\w$]+)*)\],([\w$]+)\)")
# ``SomeBase.call(this,Vh(),null,'B7ED...',serializer)``: the arguments are
# moduleBase, relative path, policy name.
_PROXY_POLICY = re.compile(r"\.call\(this,[^;{}]{0,120}?'([0-9A-F]{32})'")


class BuildDiscoveryError(RuntimeError):
    """The live build identifiers could not be determined."""


@dataclass(frozen=True)
class GwtBuild:
    strong_name: str
    policy_hash: str
    # "discovered", "configured", "fallback" (last known good) or "default".
    source: str = "discovered"

    def same_ids(self, other: GwtBuild | None) -> bool:
        return (
            other is not None
            and self.strong_name == other.strong_name
            and self.policy_hash == other.policy_hash
        )

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


DEFAULT_BUILD = GwtBuild(DEFAULT_STRONG_NAME, DEFAULT_POLICY_HASH, source="default")


# ── Parsing (pure, so it can be tested on captured files) ───────────────


def parse_strong_name(bootstrap_js: str, user_agent: str = USER_AGENT_PERMUTATION) -> str:
    """Pick the strong name for ``user_agent`` out of a ``*.nocache.js``."""
    strings = dict(_STRING_VAR.findall(bootstrap_js))

    def value(token: str) -> str | None:
        return strings.get(token)

    default_locale: str | None = None
    any_locale: str | None = None
    for props, perm in _PERMUTATION.findall(bootstrap_js):
        strong = value(perm)
        if strong is None or not _HEX32.match(strong):
            continue
        values = [value(p) for p in props.split(",")]
        if user_agent not in values:
            continue
        # Soft permutations for other locales share the strong name, so any
        # match will do; prefer the "default" locale row when present.
        if "default" in values:
            default_locale = default_locale or strong
        any_locale = any_locale or strong

    found = default_locale or any_locale
    if found is None:
        raise BuildDiscoveryError(
            f"no '{user_agent}' permutation in {MODULE_SCRIPT}; the bootstrap format "
            "may have changed"
        )
    return found


def policy_candidates(permutation_js: str) -> list[str]:
    """Policy hashes passed to RPC proxy constructors, in order of appearance."""
    seen: dict[str, None] = {}
    for match in _PROXY_POLICY.findall(permutation_js):
        seen.setdefault(match, None)
    return list(seen)


# ── Fetching ─────────────────────────────────────────────────────────────


def _get(client: httpx.Client, url: str) -> str:
    resp = client.get(url)
    resp.raise_for_status()
    return resp.text


def discover(base_url: str = DEFAULT_BASE_URL, *, client: httpx.Client | None = None) -> GwtBuild:
    """Fetch and return the identifiers of the build Lose It is serving now.

    Raises :class:`BuildDiscoveryError` (or an ``httpx`` error) on failure.
    """
    base = base_url if base_url.endswith("/") else base_url + "/"
    owned = client is None
    http = client or httpx.Client(timeout=_TIMEOUT, follow_redirects=True)
    try:
        strong = parse_strong_name(_get(http, base + MODULE_SCRIPT))
        candidates = policy_candidates(_get(http, f"{base}{strong}.cache.js"))
        if not candidates:
            raise BuildDiscoveryError(
                f"no RPC proxy policy hashes found in {strong}.cache.js"
            )
        for policy in candidates:
            try:
                manifest = _get(http, f"{base}{policy}.gwt.rpc")
            except httpx.HTTPStatusError:
                continue
            if SERVICE_MARKER in manifest:
                return GwtBuild(strong, policy, source="discovered")
        raise BuildDiscoveryError(
            f"none of {len(candidates)} policy candidate(s) in {strong}.cache.js "
            "belong to LoseItRemoteService"
        )
    finally:
        if owned:
            http.close()


# ── Process-wide cache ───────────────────────────────────────────────────


@dataclass
class _Entry:
    build: GwtBuild | None = None  # last successful discovery
    checked_at: float = 0.0  # when discovery last ran, success or not
    lock: threading.Lock | None = None


_entries: dict[str, _Entry] = {}
_entries_lock = threading.Lock()


def _entry(base_url: str) -> _Entry:
    with _entries_lock:
        entry = _entries.get(base_url)
        if entry is None:
            entry = _entries[base_url] = _Entry(lock=threading.Lock())
        return entry


def _attempt(base_url: str, entry: _Entry) -> GwtBuild | None:
    """Run discovery and record the outcome. Caller holds ``entry.lock``."""
    entry.checked_at = time.monotonic()
    try:
        found = discover(base_url)
    except Exception as exc:  # noqa: BLE001 - logged; callers fall back
        logger.warning("could not discover the Lose It web build: %s: %s",
                       type(exc).__name__, str(exc)[:200])
        return None
    if not found.same_ids(entry.build):
        logger.info(
            "Lose It web build: strong_name=%s policy_hash=%s",
            found.strong_name,
            found.policy_hash,
        )
    entry.build = found
    return found


def _known(entry: _Entry) -> GwtBuild:
    if entry.build is not None:
        return GwtBuild(entry.build.strong_name, entry.build.policy_hash, source="fallback")
    return DEFAULT_BUILD


def current(base_url: str = DEFAULT_BASE_URL) -> GwtBuild:
    """The build to use now. Never raises.

    Discovers on first use and again once ``TTL_SECONDS`` have passed. If
    discovery fails, it returns the last good values, or the built-in defaults.
    """
    entry = _entry(base_url)
    assert entry.lock is not None
    with entry.lock:
        if entry.checked_at and time.monotonic() - entry.checked_at < TTL_SECONDS:
            return entry.build or _known(entry)
        return _attempt(base_url, entry) or _known(entry)


def refresh(base_url: str = DEFAULT_BASE_URL) -> GwtBuild | None:
    """Force a fresh lookup after the server rejected our identifiers.

    Returns the newly found build, or ``None`` if nothing was found (lookup
    failed, or it ran within the last ``REFRESH_COOLDOWN_SECONDS``).
    """
    entry = _entry(base_url)
    assert entry.lock is not None
    with entry.lock:
        if entry.checked_at and (
            time.monotonic() - entry.checked_at < REFRESH_COOLDOWN_SECONDS
        ):
            # Someone just checked; their answer stands. Returning it lets a
            # caller whose client predates that check still pick it up.
            return entry.build
        return _attempt(base_url, entry)


def reset_cache() -> None:
    """Forget every discovered build. For tests."""
    with _entries_lock:
        _entries.clear()
