import json

import pytest

from scripts.enterprise_cells import _unique_items, parse, render


def two_cells():
    return {
        "version": 1, "namespace": "fixture-cells",
        "cells": [
            {"id": "east", "tenants": {"tenant-one": "one.cells.invalid"}},
            {"id": "west", "tenants": {"tenant-two": "two.cells.invalid"}},
        ],
    }


def test_cell_layout_produces_separate_networks_and_no_direct_studio_ports(tmp_path):
    layout = parse(two_cells())
    target = tmp_path / "fixture"
    render(layout, target, 17985)
    config = (target / "router.conf").read_text(encoding="utf-8")
    assert 'default "";' in config
    assert "one.cells.invalid http://studio-east:8081;" in config
    assert "two.cells.invalid http://studio-west:8081;" in config
    assert "proxy_next_upstream off;" in config
    config = json.loads((target / "router.compose.json").read_text(encoding="utf-8"))
    assert config["services"]["router"]["ports"] == ["127.0.0.1:17985:8081"]
    east = (target / "east.override.yaml").read_text(encoding="utf-8")
    west = (target / "west.override.yaml").read_text(encoding="utf-8")
    assert "ports: !reset []" in east and "ports: !reset []" in west
    assert "fixture-cells-east-ingress" in east and "fixture-cells-east-ingress" not in west
    assert "fixture-cells-west-ingress" in west and "fixture-cells-west-ingress" not in east


@pytest.mark.parametrize(("tenants", "message"), [
    ({"tenant-one": "two.cells.invalid"}, "duplicate tenant"),
    ({"tenant-two": "one.cells.invalid"}, "duplicate tenant hostname"),
    ({"tenant-two": "two.cells.invalid; return 200;"}, "invalid or duplicate tenant hostname"),
])
def test_cell_layout_rejects_ambiguous_and_untrusted_routes(tenants, message):
    manifest = two_cells()
    manifest["cells"][1]["tenants"] = tenants
    with pytest.raises(ValueError, match="(?i)" + message):
        parse(manifest)


def test_cell_layout_rejects_duplicate_json_members_and_reserved_names():
    with pytest.raises(ValueError, match="Duplicate field"):
        json.loads('{"version":1,"version":2}', object_pairs_hook=_unique_items)
    manifest = two_cells()
    manifest["cells"][0]["id"] = "front"
    with pytest.raises(ValueError, match="cell identifier"):
        parse(manifest)
