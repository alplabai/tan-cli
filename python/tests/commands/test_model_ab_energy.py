# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1676: `tan model ab` shows the measured energy difference, and names
the model that needs less only when the difference is above the noise. Runs
without hardware and without the optional `model` extra."""
from __future__ import annotations

import pytest

from tan.commands import model_host_cmd
from tan.model.measure import RunResult
from tests.commands.test_model_device_command import app, invoke, proj, runner


def pairs(*active_raw: int, rail: str = "+5V", samples: bool = True) -> str:
    """A capture with one (active, idle) pair of 1 s and 10 inferences per
    argument. Idle is 1000 counts of 1 mW, so N counts are (N - 1000) / 10 mJ
    per inference."""
    text = (f'ENERGY-CFG {{"rail": "{rail}", "power_lsb_w": 0.001, "cycles_per_s": 1000000, '
            f'"windows": {len(active_raw)}, "npu_dispatched": true}}\n')
    for w, raw in enumerate(active_raw):
        if samples:
            text += (f"ENERGY-S {w} active 0 {raw}\nENERGY-S {w} active 1000000 {raw}\n"
                     f"ENERGY-S {w} idle 0 1000\nENERGY-S {w} idle 1000000 1000\n")
        text += f"ENERGY-W {w} active 2 1000000 1000.0 10\nENERGY-W {w} idle 2 1000000 1000.0 0\n"
    return text


def ab(tmp_path, a: str, b: str) -> tuple[dict, str]:
    """`(data.comparison, text output)` of `ab --device` on two captures."""
    p = proj(tmp_path, **{"a.txt": a, "b.txt": b})
    args = ["ab", "--device", "--capture", "a.txt", "--against-capture", "b.txt", "--project", str(p)]
    code, doc = invoke(*args)
    text = runner.invoke(app, args, catch_exceptions=False)
    assert code == 0 and text.exit_code == 0, doc
    return doc["data"]["comparison"], text.output


def energy_fields(c: dict) -> tuple:
    return c["energyDeltaMjPerInference"], c["energyDeltaResolved"], c["energyDeltaReason"]


HIGH = pairs(2990, 3010)       # 199 and 201 mJ: mean 200, standard error 1
JUST_LOWER = pairs(2980, 3000)  # mean 199, standard error 1
LOW = pairs(1990, 2010)        # mean 100, standard error 1


@pytest.mark.parametrize("a, b, delta, line", [
    (HIGH, LOW, -100.0, "energy: B needs 100 mJ less per inference than A"),
    (LOW, HIGH, 100.0, "energy: A needs 100 mJ less per inference than B"),
])
def test_a_difference_above_the_noise_names_the_model(tmp_path, a, b, delta, line):
    c, text = ab(tmp_path, a, b)
    assert energy_fields(c) == (delta, True, None)
    assert line in text


@pytest.mark.parametrize("a, b, delta, lower", [(HIGH, JUST_LOWER, -1.0, "B"), (JUST_LOWER, HIGH, 1.0, "A")])
def test_a_difference_inside_the_noise_names_no_model(tmp_path, a, b, delta, lower):
    c, text = ab(tmp_path, a, b)
    assert energy_fields(c) == (delta, False, None)
    assert (f"energy: measured difference 1 mJ per inference ({lower} lower), "
            "smaller than the measurement noise") in text
    assert " needs " not in text


@pytest.mark.parametrize("a, b, who", [
    (pairs(3000), pairs(2000), "A and B have"),
    (pairs(3000), LOW, "A has"),
    (HIGH, pairs(2000), "B has"),
])
def test_one_pair_keeps_the_number_but_names_no_model(tmp_path, a, b, who):
    c, text = ab(tmp_path, a, b)
    reason = f"{who} only one measurement pair; at least 2 pairs on both sides are needed to know the noise"
    assert energy_fields(c) == (-100.0, None, reason)
    assert ("energy: measured difference 100 mJ per inference (B lower), "
            f"not checked against the measurement noise: {reason}") in text
    assert " needs " not in text


def test_a_zero_difference_is_not_called_the_same_energy(tmp_path):
    c, text = ab(tmp_path, HIGH, HIGH)
    assert energy_fields(c) == (0.0, False, None)
    assert "energy: no energy difference measured" in text


def test_with_no_spread_any_difference_counts_as_resolved(tmp_path):
    c, text = ab(tmp_path, pairs(3000, 3000), pairs(2999, 2999))
    assert energy_fields(c) == (-0.1, True, None)
    assert "energy: B needs 0.1 mJ less per inference than A" in text


NONE = pairs(3000, 3000, samples=False)
NOISY = pairs(1005, 996)       # +0.5 and -0.4 mJ: below its own noise (tan-cli#1387)


@pytest.mark.parametrize("a, b, reason", [
    (NONE, HIGH, "A has no energy value"),
    (HIGH, NONE, "B has no energy value"),
    (NONE, NONE, "A and B have no energy value"),
    (NOISY, HIGH, "A has an energy value below the measurement noise"),
    (HIGH, NOISY, "B has an energy value below the measurement noise"),
    (NOISY, NOISY, "A and B have an energy value below the measurement noise"),
    (NOISY, NONE, "A has an energy value below the measurement noise and B has no energy value"),
    (HIGH, pairs(1990, 2010, rail="+3V3"),
     "A was measured on +5V and B on +3V3, so the values are not comparable"),
])
def test_no_difference_says_why(tmp_path, a, b, reason):
    c, text = ab(tmp_path, a, b)
    assert energy_fields(c) == (None, None, reason)
    assert f"energy not compared: {reason}" in text


def test_the_host_route_has_the_same_keys_and_no_energy(tmp_path, monkeypatch):
    p = proj(tmp_path, **{"a.onnx": "a", "b.onnx": "bb"})
    monkeypatch.setattr(model_host_cmd, "missing_extra_modules", lambda verb: [])
    monkeypatch.setattr(model_host_cmd, "_measure", lambda path, *_: (
        RunResult("cpu-host", 2.0 if path.name == "a.onnx" else 1.0, 0, None, None, 5), "sample"))
    args = ["ab", "a.onnx", "--against", "b.onnx", "--project", str(p)]
    code, doc = invoke(*args)
    assert code == 0, doc
    assert doc["data"]["comparison"] == {
        "faster": "b", "latencyRatio": 0.5, "aLatencyMs": 2.0, "bLatencyMs": 1.0, "sizeDeltaBytes": 1,
        "energyDeltaMjPerInference": None, "energyDeltaResolved": None,
        "energyDeltaReason": "A and B have no energy value",
    }
    assert "energy" not in runner.invoke(app, args, catch_exceptions=False).output
