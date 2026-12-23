# SPDX-License-Identifier: Apache-2.0
"""Real-model proof: compile a real int8 model with Vela for the E8 Ethos-U85.

Two model sources, either of which is enough for this test to run:

  1. ``$TAN_REAL_INT8_MODEL``: a path to one ``.tflite`` file. The public model
     is TFLite Micro's "person detect" MobileNet (44 operators, Apache-2.0,
     The TensorFlow Authors); ``scripts/fetch_person_detect_model.py`` downloads
     it at a fixed commit and checks its sha256. The ``vela-real-model`` job in
     ``parity.yml`` does exactly that on every run (tan-cli#1682).
  2. The PRIVATE alp-sdk-internal repo
     (``$ALP_SDK_INTERNAL/vendors/alif-ethos-u/sample-models/*_int8.tflite``)
     -- for a licensed/production model that cannot be made public (mirrors
     ``test_deepx_yolo_internal.py``'s reasoning for its own DeepX fixture).

With neither, or without `vela` (ethos-u-vela), the test skips. Setting
``TAN_REAL_INT8_MODEL`` is a request to run the proof, so then nothing skips:
a missing file or a missing `vela` is a failure. That is what stops the CI job
from going green without compiling anything.

It is the SoM-credibility proof that the Ethos-U/Vela pipeline compiles a real
production model for the AEN801 (E8) accelerator configs, not just the tiny
hermetic fixture in test_adapters.py.

The model used to be looked up in alp-sdk, as
``tests/fixtures/models/person_detect_int8.tflite``. That file never landed
there: alplabai/alp-sdk#1470 merged on 2026-09-25 without it, so the proof
skipped in every run (tan-cli#1682). alp-sdk ships only ``tiny_int8.tflite``, a
712-byte, 1-operator toy, and it is deliberately NOT accepted here (tan-cli#791):
at ``ethos-u55-256`` it compiles and would report PASSED for a proof that did
not happen.

Moved here from alp-sdk's tests/scripts/test_vela_yolo_internal.py (ADR-0028
Task 6) -- see test_deepx_yolo_internal.py's docstring for why.
`cutting-a-tan-release`'s pre-tag checklist names all three node IDs -- this
test's two, plus its DeepX sibling's -- and has the releaser run them with `-v`
and RECORD the per-node-id result. A SKIP does not block the tag; an UNRECORDED
result does. (`-rA` cannot be counted instead: it groups skips by location and
reason, so this file's two node IDs share ONE `SKIPPED [2] ...` line.)

Run (vela on PATH):
    python scripts/fetch_person_detect_model.py /tmp/person_detect_int8.tflite
    TAN_REAL_INT8_MODEL=/tmp/person_detect_int8.tflite \\
      python -m pytest -v tests/model/test_vela_yolo_internal.py
Or, for a licensed/private model instead:
    ALP_SDK_INTERNAL=../alp-sdk-internal \\
      python -m pytest -v tests/model/test_vela_yolo_internal.py
"""
import os
import shutil
from collections.abc import Mapping
from pathlib import Path

import pytest

from tan.model.adapters.ethos_u import VelaAdapter

# See test_deepx_yolo_internal.py's comment on this depth: FOUR levels below
# the tan-cli repo root, not the alp-sdk original's two.
_ROOT = Path(__file__).resolve().parents[3]


def _model_and_skip_reason(environ: Mapping[str, str]) -> tuple[Path | None, str | None]:
    """The model to compile, or why there is nothing to run."""
    named = environ.get("TAN_REAL_INT8_MODEL")
    if named:
        return Path(named), None

    internal = Path(environ.get("ALP_SDK_INTERNAL") or _ROOT.parent / "alp-sdk-internal")
    models = sorted((internal / "vendors/alif-ethos-u/sample-models").glob("*_int8.tflite"))
    if not models:
        return None, (
            "no real int8 model: set TAN_REAL_INT8_MODEL to the file "
            "scripts/fetch_person_detect_model.py downloads, or ALP_SDK_INTERNAL "
            "to an alp-sdk-internal checkout with private sample-models. alp-sdk "
            "ships only the 1-operator tiny_int8.tflite, which is not accepted "
            "here (tan-cli#1682)")
    if shutil.which("vela") is None:
        return None, "vela (ethos-u-vela) not installed"
    return models[0], None


_MODEL, _SKIP_REASON = _model_and_skip_reason(os.environ)


@pytest.mark.skipif(_SKIP_REASON is not None, reason=str(_SKIP_REASON))
@pytest.mark.parametrize("accel_config", ["ethos-u85-256", "ethos-u55-256"])
def test_vela_compiles_real_model_for_e8(tmp_path, accel_config):
    """A real int8 .tflite -> a vela_tflite blob for the E8 accel configs.

    Proves op-support + a real arena/SRAM footprint on a production-scale model
    (NOT on-device correctness, which is silicon + Ethos-U HAL gated).
    """
    src = tmp_path / _MODEL.name
    shutil.copy(_MODEL, src)
    blob = VelaAdapter().compile(src, accel_config=accel_config, out_dir=tmp_path)
    assert blob.format == "vela_tflite"
    assert blob.payload[4:8] == b"TFL3"
    # A real (non-toy) model yields a real, nonzero reported footprint on
    # BOTH figures -- not just one or the other. A regression to the KiB/bytes
    # unit bug (arena sourced from vela's `arena_cache_size` config knob, and
    # `sram_memory_used` misread as bytes instead of KiB) silently zeroed
    # req_sram_kib while leaving arena_bytes looking plausible (384), so this
    # must assert req_sram_kib specifically, not just "either one is nonzero".
    assert blob.req_sram_kib > 0
    assert blob.arena_bytes > 0


def test_a_named_model_never_skips(tmp_path, monkeypatch):
    """The CI job's only protection against a green run that compiled nothing."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    missing = tmp_path / "missing.tflite"
    assert _model_and_skip_reason({"TAN_REAL_INT8_MODEL": str(missing)}) == (missing, None)


def test_without_a_model_the_skip_says_how_to_get_one(tmp_path):
    model, reason = _model_and_skip_reason({"ALP_SDK_INTERNAL": str(tmp_path)})
    assert model is None
    assert "fetch_person_detect_model.py" in reason
