"""Drift check: do the RPC templates still match Cronometer's live web app?

A GWT type signature is a checksum of the class's serialized fields, so a
field change on Cronometer's side (issue #13) shows up here as a missing
signature before any user hits it. The policy lists classes, not methods, so
a removed RPC method (getFood, December 2026) passes that check; the method
check looks for each method name in the web app's compiled JavaScript instead.
Run with ``pytest -m drift``.
"""

import re

import pytest
import requests

from cronometer_mcp import client

# Templates nothing calls any more; their stale types are expected.
DEAD_TEMPLATES = {"GWT_FIND_FOODS"}

SIGNATURE_RE = re.compile(r"[\w.$\[;]+/\d{6,}")


def template_signatures() -> dict[str, set[str]]:
    """Type signatures used by each live GWT_* RPC template in client.py."""
    return {
        name: set(SIGNATURE_RE.findall(value))
        for name, value in vars(client).items()
        if name.startswith("GWT_")
        and isinstance(value, str)
        and name not in DEAD_TEMPLATES
        and SIGNATURE_RE.search(value)
    }


def policy_signatures(policy_text: str) -> set[str]:
    """Signatures listed in a GWT .gwt.rpc serialization policy file."""
    sigs = set()
    for line in policy_text.splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 7:
            sigs.add(cols[5])
    return sigs


def missing_signatures(
    templates: dict[str, set[str]], policy: set[str]
) -> dict[str, set[str]]:
    """Template name -> signatures the policy no longer accepts."""
    assert templates and policy, "empty scan: the check would pass without checking"
    return {
        name: sigs - policy for name, sigs in templates.items() if sigs - policy
    }


def template_methods() -> dict[str, str]:
    """Template name -> the RPC method each live GWT_* template calls.

    The method is the fourth string of the request's string table, after the
    module base, the policy header and the service interface."""
    found = {}
    for name, value in vars(client).items():
        if (name.startswith("GWT_") and isinstance(value, str)
                and name not in DEAD_TEMPLATES and value.startswith("7|0|")):
            found[name] = value.split("|")[6]
    return found


def missing_methods(templates: dict[str, str], js: str) -> dict[str, str]:
    """Template name -> method whose name the web app's JavaScript no longer
    contains. The GWT proxy names each method in a string literal."""
    assert templates and js, "empty scan: the check would pass without checking"
    return {
        name: method for name, method in templates.items()
        if f"'{method}'" not in js and f'"{method}"' not in js
    }


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "cronometer-mcp/0.1"})
    return s


def _fetch_cache_js(s: requests.Session) -> tuple[str, str]:
    """(permutation hash, its cache.js), found the way the client finds them."""
    nocache = s.get(client.GWT_NOCACHE_JS_URL, timeout=30)
    nocache.raise_for_status()
    perm = re.search(r"='([A-F0-9]{32})'", nocache.text)
    assert perm, "permutation hash not found in nocache.js: discovery is broken"

    cache = s.get(
        client.GWT_CACHE_JS_URL.replace("{permutation}", perm.group(1)), timeout=60
    )
    cache.raise_for_status()
    return perm.group(1), cache.text


def fetch_live_js() -> str:
    """The web app's compiled JavaScript: cache.js plus every deferred
    fragment (deferredjs/<permutation>/1.cache.js, 2, ... until a 404).
    Most RPC proxies live in the fragments."""
    s = _session()
    perm, js = _fetch_cache_js(s)
    parts = [js]
    for i in range(1, 200):
        frag = s.get(f"{client.DEFAULT_GWT_MODULE_BASE}deferredjs/{perm}/{i}.cache.js",
                     timeout=60)
        if frag.status_code == 404:
            break
        frag.raise_for_status()
        parts.append(frag.text)
    return "\n".join(parts)


def fetch_live_policy() -> str:
    """Fetch the policy the same way the client discovers its hashes."""
    s = _session()
    _, cache_js = _fetch_cache_js(s)
    header = re.search(r"'app','([A-F0-9]{32})'", cache_js)
    assert header, "GWT header not found in cache.js: discovery is broken"

    policy = s.get(f"{client.DEFAULT_GWT_MODULE_BASE}{header.group(1)}.gwt.rpc",
                   timeout=30)
    policy.raise_for_status()
    return policy.text


def test_missing_signatures_names_changed_type():
    """Offline: the old Serving signature from issue #13 is reported by name."""
    templates = {"GWT_UPDATE_DIARY": {
        "com.cronometer.shared.entries.models.Serving/2553599101",
        "com.cronometer.shared.entries.models.Day/782579793",
    }}
    policy = policy_signatures(
        "com.cronometer.shared.entries.models.Serving, true, true, true, true, "
        "com.cronometer.shared.entries.models.Serving/2895043750, 2895043750\n"
        "com.cronometer.shared.entries.models.Day, true, true, true, true, "
        "com.cronometer.shared.entries.models.Day/782579793, 782579793\n"
    )
    assert missing_signatures(templates, policy) == {
        "GWT_UPDATE_DIARY": {"com.cronometer.shared.entries.models.Serving/2553599101"}
    }


def test_empty_scan_cannot_pass():
    """Offline: an empty template or policy scan is an error, not a clean result."""
    with pytest.raises(AssertionError):
        missing_signatures({}, set())
    with pytest.raises(AssertionError):
        missing_signatures({}, {"a.B/123456"})
    with pytest.raises(AssertionError):
        missing_signatures({"GWT_X": {"a.B/123456"}}, set())


def test_templates_found():
    """Offline: the scan sees the write templates, so a pass means something."""
    names = template_signatures()
    assert "GWT_UPDATE_DIARY" in names
    assert "GWT_FIND_FOODS" not in names


def test_missing_methods_names_removed_method():
    """Offline: a method the JavaScript no longer names is reported."""
    js = "Qug(a.b,'editFood',new hpg(a,b,c,d,e));CJq='removeServing',"
    templates = {"GWT_EDIT_FOOD": "editFood", "GWT_REMOVE_SERVING": "removeServing",
                 "GWT_GET_FOOD": "getFood"}
    # getFoodFromJSON and getFoodUsage are still there; getFood alone is not.
    js += "HIq='getFoodFromJSON',IIq='getFoodUsage'"
    assert missing_methods(templates, js) == {"GWT_GET_FOOD": "getFood"}


def test_empty_method_scan_cannot_pass():
    """Offline: no templates or no JavaScript is an error, not a clean result."""
    with pytest.raises(AssertionError):
        missing_methods({}, "'x'")
    with pytest.raises(AssertionError):
        missing_methods({"GWT_X": "x"}, "")


def test_template_methods_found():
    """Offline: the scan reads each template's method name."""
    methods = template_methods()
    assert methods["GWT_UPDATE_DIARY"] == "updateDiary"
    assert methods["GWT_AUTHENTICATE"] == "authenticate"
    assert "GWT_FIND_FOODS" not in methods


@pytest.mark.drift
def test_template_methods_still_exist():
    missing = missing_methods(template_methods(), fetch_live_js())
    assert len(missing) < len(template_methods()), (
        "no RPC method name found in the web app's JavaScript: the scan is broken"
    )
    assert not missing, (
        "Cronometer's web app no longer calls these RPC methods; they were "
        f"probably removed and the tools using them need another route: {missing}"
    )


@pytest.mark.drift
def test_templates_match_live_policy():
    missing = missing_signatures(
        template_signatures(), policy_signatures(fetch_live_policy())
    )
    assert not missing, (
        "Cronometer's serialization policy no longer accepts these types; "
        f"the class changed and the template needs re-deriving: {missing}"
    )
