import copy
from importlib import resources

import pytest
import yaml

from sla_engine.policy import PolicyError, load_policy, parse_policy


@pytest.fixture
def raw():
    return yaml.safe_load(resources.files("sla_engine").joinpath("defaults/policy.yaml").read_text())


def test_bundled_policy_loads(policy):
    assert policy.priorities == ("P1", "P2", "P3", "P4")
    assert policy.target("P1", "enterprise").first_response_s == 15 * 60
    assert policy.calendar_for("P1", "standard").always_on
    assert policy.calendar_for("P3", "standard").timezone == "America/Chicago"


def test_policy_from_a_file(tmp_path, raw):
    path = tmp_path / "p.yaml"
    path.write_text(yaml.safe_dump(raw))
    assert load_policy(path).default_priority == "P2"


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda r: r["targets"]["P2"].update(calendar="nope"), "unknown calendar"),
        (lambda r: r["targets"]["P3"]["resolution_minutes"].pop("business"), "missing target for tier"),
        (lambda r: r["thresholds"].update(escalate=0.5), "ascending"),
        (lambda r: r["calendars"]["us_central_business"].update(timezone="Mars/Olympus"), "unknown timezone"),
        (
            lambda r: r["calendars"]["us_central_business"]["hours"].update(mon=["18:00", "08:00"]),
            "open before it closes",
        ),
        (lambda r: r["defaults"].update(priority="P9"), "defaults.priority"),
        (lambda r: r["channels"].pop("manager"), "no channel"),
    ],
)
def test_invalid_policies_fail_at_load(raw, mutate, message):
    bad = copy.deepcopy(raw)
    mutate(bad)
    with pytest.raises(PolicyError, match=message):
        parse_policy(bad)
