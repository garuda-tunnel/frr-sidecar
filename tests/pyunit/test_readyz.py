"""Tests for the probe server constants in garuda_frr.vty_bridge.

/readyz and /livez must bind 0.0.0.0:9179 (tested structurally via constants,
not a live socket) and be served by the READYZ_APP, distinct from the main
vty_bridge app which binds 127.0.0.1:7890. Their behaviour is covered in
test_liveness.py.
"""

from __future__ import annotations

import garuda_frr.vty_bridge as vty_bridge


def test_probe_server_constants():
    """The probe server must bind 0.0.0.0:9179: kubelet reaches it via the pod IP."""
    assert vty_bridge._READYZ_PORT == 9179
    assert vty_bridge._READYZ_BIND == "0.0.0.0"


def test_probe_routes_live_on_the_host_reachable_app():
    """Both probe paths are registered on the 0.0.0.0 app, not on the loopback bridge."""
    rules = {rule.rule for rule in vty_bridge.readyz_app.url_map.iter_rules()}
    assert {"/readyz", "/livez"} <= rules
    assert not {"/readyz", "/livez"} & {
        rule.rule for rule in vty_bridge.app.url_map.iter_rules()
    }


def test_existing_health_endpoint_unaffected():
    """Existing /health endpoint on the original app still returns 200."""
    vty_bridge.app.testing = True
    resp = vty_bridge.app.test_client().get("/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}
