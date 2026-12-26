from contextlib import ExitStack

import pytest

from scripts.qualification import faults


class FakeLab:
    project = "syndra-patroni-qualification-aabbcc112233"

    def __init__(self):
        self.operations = []
        self.foreign = ""

    def command(self, *args, **kwargs):
        if args[0] == "ps":
            return str((*faults.NODES, *faults.VOTERS).index(args[-1])) * 64
        if args[0] == "inspect":
            name = (*faults.NODES, *faults.VOTERS)[int(args[1][0])]
            return f"{'different' if name == self.foreign else self.project} {name}"
        assert kwargs.get("docker") is True
        self.operations.append(args)


def test_three_voters_internal_only_distinct_storage_and_initial_cluster():
    rendered = faults.overlay()
    services = rendered["services"]
    assert set(services) == set(faults.VOTERS)
    assert set(rendered["volumes"]) == {"etcd2", "etcd3"}
    for name, spec in services.items():
        if name != "etcd":
            assert spec["networks"] == {"dcs": {}}
            assert spec["volumes"] == [name + ":/etcd-data"]
        assert "ports" not in spec
        cluster = next(c for c in spec["command"] if c.startswith("--initial-cluster="))
        assert all(f"{voter}=http://{voter}:2380" in cluster for voter in faults.VOTERS)


@pytest.mark.parametrize("fault", faults.FAULTS)
def test_only_owned_members_faulted_and_healed_even_on_interruption(fault):
    lab = FakeLab()
    with pytest.raises(KeyboardInterrupt), ExitStack() as cleanup:
        faults.inject(lab, fault, "pg1", cleanup)
        raise KeyboardInterrupt
    actions = lab.operations
    if fault == "quorum":
        assert [a[0] for a in actions] == ["pause", "pause", "unpause", "unpause"]
        assert actions[0][1] != actions[1][1]
        assert [a[1] for a in actions[:2]] == [a[1] for a in actions[:1:-1]]
    elif fault == "partition":
        assert actions[0][:3] == ("network", "disconnect", lab.project + "_dcs")
        assert actions[1][:2] == ("network", "connect")
        assert actions[0][2:] == actions[1][2:]
    else:
        assert actions == [("pause", "0" * 64), ("unpause", "0" * 64)]


def test_partial_fault_unwinds_without_touching_foreign_member():
    lab = FakeLab()
    lab.foreign = "etcd3"
    with pytest.raises(ValueError, match="Wrong project"), ExitStack() as cleanup:
        faults.inject(lab, "quorum", "pg1", cleanup)
    assert lab.operations == [("pause", "4" * 64), ("unpause", "4" * 64)]
    with pytest.raises(ValueError), ExitStack() as cleanup:
        faults.inject(lab, "pause", "elsewhere", cleanup)
    assert len(lab.operations) == 2


@pytest.fixture
def site_input():
    import json
    from pathlib import Path

    return json.loads(Path("deploy/qualification/staging.example.json").read_bytes())


@pytest.mark.parametrize(
    ("key", "change"),
    [
        ("zones", ["one", "one", "two"]),
        ("tenants", ["one", "one"]),
        ("databases", "0.0.0.0/0"),
        ("applications", "10.74.30.0/24"),
        ("applications", "127.0.0.0/24"),
        ("databases", "10.74.30.1/32"),
        ("identity", "10.74.30.2/32"),
        ("service_image", "registry.example.invalid/syndra:latest"),
        ("domain", "http://127.0.0.1"),
        ("api_key", "private"),
    ],
)
def test_site_rejects_unsafe_or_incomplete_inputs(site_input, key, change):
    from scripts.qualification.staging import Site

    with pytest.raises(ValueError):
        Site.model_validate({**site_input, key: change})


def test_review_render_is_distinct_from_deployment(site_input, tmp_path):
    import json

    from scripts.qualification.external import digest
    from scripts.qualification.staging import Site, render

    site = Site.model_validate(site_input)
    out = tmp_path / "review"
    render(site, out)
    with pytest.raises(FileExistsError):
        render(site, out)
    report = json.loads((out / "inventory.json").read_bytes())
    assert report["state"] == "BLOCKED"
    assert len(report["placement"]) == 3
    files = {}
    for filename, expected in report["files"].items():
        data = (out / filename).read_bytes()
        assert digest(data) == expected
        files[filename] = json.loads(data)
    items = files["target-roles.json"]["items"]
    assert all(
        obj["metadata"]["namespace"] == site.namespace + "-target" for obj in items
    )
    roles = {
        obj["metadata"]["name"]: obj["rules"][0]
        for obj in items
        if obj["kind"] == "Role"
    }
    assert len(roles) == 2
    assert roles["exercise-observer"]["verbs"] == ["get"]
    assert roles["exercise-writer"]["verbs"] == ["patch"]
    assert all(rule["resourceNames"] == ["exercise-probe"] for rule in roles.values())
    values = files["values.json"]
    assert values["databaseDurability"] == "remote_apply"
    assert values["api"]["admission"] == "fixed"
    assert values["worker"]["tenants"] == "test-east,test-west"
    for kind in ["api", "worker"]:
        assert values[kind]["replicas"] == 2
        topology = files[f"{kind}-patch.json"]["spec"]["template"]["spec"][
            "topologySpreadConstraints"
        ][0]
        assert topology["whenUnsatisfiable"] == "DoNotSchedule"
        assert topology["minDomains"] == 3
        assert files[f"{kind}-pdb.json"]["spec"]["minAvailable"] == 1
    assert files["ingress.json"]["spec"]["tls"][0]["secretName"] == "syndra-tls"

    for i in range(1, 4):
        voter = files[f"dcs{i}.json"]
        assert voter["client-transport-security"]["client-cert-auth"]
        assert voter["peer-transport-security"]["client-cert-auth"]
        assert len(voter["initial-cluster"].split(",")) == 3
        member = files[f"pg{i}.json"]
        assert member["restapi"]["verify_client"] == "required"
        assert member["watchdog"]["mode"] == "required"
        assert len(member["etcd3"]["hosts"]) == 3
        dcs = member["bootstrap"]["dcs"]
        assert dcs["synchronous_mode_strict"] and not dcs["failsafe_mode"]
        parameters = dcs["postgresql"]["parameters"]
        assert parameters["synchronous_commit"] == "remote_apply"
        assert parameters["archive_mode"] == "on"
        assert "archive-push" in parameters["archive_command"]
        assert "archive-get" in parameters["restore_command"]


def test_external_kit_binds_reproducers_contracts_and_reports_no_approval():
    import json

    from scripts.qualification.assessor import ROOT, build
    from scripts.qualification.external import digest

    state = {
        "identity": "a" * 64,
        "inputs": {
            "artifacts": {"candidate.whl": "a" * 64},
            "config_sha256": "b" * 64,
            "source": {"sha": "a" * 40, "tree": "b" * 40, "clean": True},
        },
    }
    docs = build(state, {"capabilities": [], "assertions": {}}, ROOT)
    report = json.loads(docs["review.json"])
    assert report["state"] == "BLOCKED"
    assert report["artifacts"] == state["inputs"]["artifacts"]
    assert all(digest(docs[path]) == sha for path, sha in report["files"].items())
    assert "contracts/native-terminal.json" in docs
    assert "contracts/self-hosted-fleet.json" not in docs
    assert "contracts/saas-fleet.json" in docs
    assert all(not path.endswith((".py", ".sh", ".exe")) for path in docs)
    for group in json.loads(docs["reproducers.json"]).values():
        assert all(
            digest((ROOT / path).read_bytes()) == sha for path, sha in group.items()
        )


@pytest.mark.parametrize(
    ("replica", "ro"), [(True, "on"), (False, "on"), (False, "off")]
)
def test_sql_probe_preserves_both_flags(replica, ro):
    from contextlib import nullcontext
    from types import SimpleNamespace

    row = {"replica": replica, "ro": ro}
    connection = SimpleNamespace(
        execute=lambda _: SimpleNamespace(fetchone=lambda: row)
    )
    lab = SimpleNamespace(connect=lambda node: nullcontext(connection))
    assert faults.sql_state(lab, "pg1") == row
