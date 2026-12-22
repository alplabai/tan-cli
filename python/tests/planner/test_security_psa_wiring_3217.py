# SPDX-License-Identifier: Apache-2.0
"""
`security.psa:` (alp-sdk#3217, tan-cli#1650): TF-M app-image Kconfig emission
(`emit_tfm_conf`), PSA key slots, and the refusal of every field that would
not reach the build.

PORTED from alp-sdk `tests/scripts/test_orchestrate_security.py` at
`023002f0b`: only the imports, `_write_board` and the CLI subprocess differ.
The population cases (`assembled: false` OSPI / OPTIGA) and the failing
memory-map case stay in `test_security_psa_unassembled_ospi.py`,
`test_security_psa_optiga_population.py` and `test_resync_alp_sdk_2988.py`.
Needs an alp-sdk checkout at or after alp-sdk#3217 (`ALP_SDK_ROOT`); skips
without one.
"""

from __future__ import annotations

import shutil
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401

pytestmark = pytest.mark.skipif(
    SDK is None or not (SDK / "zephyr" / "cmake" / "alp_psa_guard.cmake").is_file(),
    reason="ALP_SDK_ROOT is not set, or names an alp-sdk before #3217 (its "
           "board.schema.json accepts persistent_slots: 0)",
)

REPO = SDK


def _write_board(tmp: Path, body: str, name: str = "board.yaml") -> Path:
    path = tmp / name
    path.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _planner_names(_bound_sdk):  # noqa: F811 -- the root must be bound first
    """Bind upstream's module-level names once `tan.planner` can be imported:
    a collection-time import would freeze the planner root too early."""
    from tan.planner import OrchestratorError, emit_tfm_conf, load_board_yaml
    from tan.planner.buildplan import _shared_artefacts
    from tan.planner.kconfig import _slice_alp_conf
    from tan.planner.secure import is_nonsecure_board_target, tfm_host_cores
    from tan.planner.validate import _validate_consistency

    globals().update(
        OrchestratorError=OrchestratorError, emit_tfm_conf=emit_tfm_conf,
        load_board_yaml=load_board_yaml, _shared_artefacts=_shared_artefacts,
        _slice_alp_conf=_slice_alp_conf, tfm_host_cores=tfm_host_cores,
        is_nonsecure_board_target=is_nonsecure_board_target,
        _validate_consistency=_validate_consistency)


V2N_HAPPY = """
name: test-v2n-board
som:
  sku: E1M-V2N101
cores:
  m33_sm:
    os: zephyr
    app: ./m33
"""


_AEN301_SECURITY_HAPPY = """
name: test-aen301-security
som:
  sku: E1M-AEN301

libraries:
  - name: mbedtls
    cores: [m55_he]

cores:
  m55_hp:
    os: zephyr
    app: ./m55_hp
  m55_he:
    os: zephyr
    app: ./m55_he

security:
  psa:
    persistent_slots: 32
    tfm: false
"""


def _tfm_on_ns(project, core: str = "m55_hp"):
    """Turn `tfm` on and move @p core to a `/ns` variant of its board
    target, in memory.  No E1M board target has a `/ns` variant (#3217),
    so this is the only way to reach the TF-M emit path."""
    project.security["psa"]["tfm"] = True
    project.cores[core].board = f"{project.cores[core].board}/ns"
    return project


# Every symbol emit_tfm_conf may write, each one defined by Zephyr v4.5.0's
# modules/trusted-firmware-m/Kconfig.tfm (BUILD_WITH_TFM + the
# TFM_CMAKE_BUILD_TYPE choice).
_TFM_DEFINED_SYMBOLS = {
    "CONFIG_BUILD_WITH_TFM",
    "CONFIG_TFM_CMAKE_BUILD_TYPE_RELEASE",
    "CONFIG_TFM_CMAKE_BUILD_TYPE_DEBUG",
    "CONFIG_TFM_CMAKE_BUILD_TYPE_MINSIZEREL",
}


def _assigned_symbols(text: str) -> set[str]:
    return {ln.split("=", 1)[0] for ln in text.splitlines()
            if ln and not ln.startswith("#")}


def test_emit_tfm_conf_happy_path(tmp_path: Path) -> None:
    """#3217: on a `/ns` target, `tfm: true` emits CONFIG_BUILD_WITH_TFM=y
    and nothing Zephyr v4.5.0 does not define -- no SB_CONFIG_TFM*, no
    CONFIG_PSA_CRYPTO_*, no CONFIG_ALP_SDK_PSA_ATTESTATION_*."""
    path = _write_board(tmp_path, _AEN301_SECURITY_HAPPY)
    project = _tfm_on_ns(load_board_yaml(path))
    out = emit_tfm_conf(project)

    assert "CONFIG_BUILD_WITH_TFM=y" in out
    assert _assigned_symbols(out) <= _TFM_DEFINED_SYMBOLS
    assert "SB_CONFIG" not in out
    # No boot.build_type -> Zephyr's choice default stays.
    assert "TFM_CMAKE_BUILD_TYPE" not in out


def test_emit_tfm_conf_absent_emits_nothing(tmp_path: Path) -> None:
    """No security.psa: block -> empty string."""
    path = _write_board(tmp_path, V2N_HAPPY)
    project = load_board_yaml(path)
    assert emit_tfm_conf(project) == ""


def test_emit_tfm_conf_tfm_false_emits_nothing(
    tmp_path: Path,
) -> None:
    """`security.psa:` block present but `tfm: false` -> empty.

    PSA Crypto runs non-secure-only (mbedTLS) -- no TF-M image.
    """
    body = """
        name: test-aen301-no-tfm
        som:
          sku: E1M-AEN301
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        security:
          psa:
            persistent_slots: 16
            tfm: false
    """
    path = _write_board(tmp_path, body)
    project = load_board_yaml(path)
    assert emit_tfm_conf(project) == ""
    assert "BUILD_WITH_TFM" not in _slice_alp_conf(
        project, project.cores["m55_hp"])


@pytest.mark.parametrize("sku,core", [
    ("E1M-AEN301", "m55_hp"),
    ("E1M-AEN801", "m55_hp"),
    ("E1M-V2N101", "m33_sm"),
])
def test_security_psa_tfm_refused_without_ns_target(
    tmp_path: Path, sku: str, core: str,
) -> None:
    """#3217: no E1M board target has a `/ns` variant, and Zephyr v4.5.0
    builds TF-M only from a non-secure app image -- `tfm: true` must be
    refused at load time, naming the targets, instead of building
    firmware with no secure image."""
    path = _write_board(tmp_path, f"""
        name: test-tfm-refused
        som:
          sku: {sku}
        cores:
          {core}:
            os: zephyr
            app: ./{core}
        security:
          psa:
            tfm: true
    """)
    with pytest.raises(OrchestratorError) as excinfo:
        load_board_yaml(path)
    msg = str(excinfo.value)
    assert "security.psa.tfm: true" in msg
    assert "/ns" in msg
    assert sku in msg
    assert f"{core}: " in msg


def test_security_psa_tfm_accepted_on_ns_target(tmp_path: Path) -> None:
    """The validator passes once a Zephyr core sits on a `/ns` target, and
    only that core's alp.conf gains CONFIG_BUILD_WITH_TFM=y."""
    path = _write_board(tmp_path, _AEN301_SECURITY_HAPPY)
    project = _tfm_on_ns(load_board_yaml(path))
    _validate_consistency(project)
    assert tfm_host_cores(project) == ["m55_hp"]
    assert "CONFIG_BUILD_WITH_TFM=y" in _slice_alp_conf(
        project, project.cores["m55_hp"])
    assert "BUILD_WITH_TFM" not in _slice_alp_conf(
        project, project.cores["m55_he"])


@pytest.mark.parametrize("board,expected", [
    ("mps2/an521/cpu0/ns", True),
    ("alp_e1m_aen801_m55_hp/ae822fa0e5597ls0/rtss_hp", False),
    ("alp_e1m_aen801_m55_hp/ae822fa0e5597ls0/rtss_hp/ns", True),
    ("nsboard", False),
    (None, False),
])
def test_is_nonsecure_board_target(board, expected) -> None:
    assert is_nonsecure_board_target(board) is expected


def test_security_psa_schema_round_trip(tmp_path: Path) -> None:
    """Schema-level: the wired security.psa fields survive the loader and
    land in BoardProject.security."""
    path = _write_board(tmp_path, _AEN301_SECURITY_HAPPY)
    project = load_board_yaml(path)
    psa = project.security["psa"]
    assert psa["persistent_slots"] == 32
    assert psa["tfm"] is False


# ---- persistent_slots -> CONFIG_MBEDTLS_PSA_KEY_SLOT_COUNT (#3217) ----


def test_persistent_slots_emitted_only_on_psa_crypto_core(
    tmp_path: Path,
) -> None:
    """`persistent_slots` lands on the core that builds mbedtls (m55_he)
    and not on the one that does not (m55_hp)."""
    project = load_board_yaml(_write_board(tmp_path, _AEN301_SECURITY_HAPPY))
    he = _slice_alp_conf(project, project.cores["m55_he"])
    hp = _slice_alp_conf(project, project.cores["m55_hp"])
    assert "CONFIG_MBEDTLS_PSA_KEY_SLOT_COUNT=32" in he
    assert "CONFIG_PSA_CRYPTO=y" in he
    assert "MBEDTLS_PSA_KEY_SLOT_COUNT" not in hp


def test_persistent_slots_non_default_refused_without_psa_crypto(
    tmp_path: Path,
) -> None:
    """No core builds PSA Crypto -> a non-default slot count would do
    nothing, so it is refused."""
    path = _write_board(tmp_path, """
        name: test-slots-no-mbedtls
        som:
          sku: E1M-AEN301
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        security:
          psa:
            persistent_slots: 32
    """)
    with pytest.raises(OrchestratorError) as excinfo:
        load_board_yaml(path)
    msg = str(excinfo.value)
    assert "security.psa.persistent_slots: 32" in msg
    assert "CONFIG_MBEDTLS_PSA_KEY_SLOT_COUNT" in msg


@pytest.mark.parametrize("value", [0, 65536])
def test_persistent_slots_out_of_range_rejected_by_schema(
    tmp_path: Path, value: int,
) -> None:
    """A zero-slot PSA Crypto core cannot hold a key (minimum 1); above
    65535 is refused before it can reach alp_psa_guard.cmake's math()."""
    path = _write_board(tmp_path, _AEN301_SECURITY_HAPPY.replace(
        "persistent_slots: 32", f"persistent_slots: {value}"))
    with pytest.raises(OrchestratorError, match="persistent_slots"):
        load_board_yaml(path)


def test_persistent_slots_follows_app_prj_conf_psa_crypto(
    tmp_path: Path,
) -> None:
    """An app prj.conf with CONFIG_PSA_CRYPTO=y counts as building PSA
    Crypto, without `libraries: [mbedtls]`."""
    app = tmp_path / "m55_hp"
    app.mkdir()
    (app / "CMakeLists.txt").write_text("", encoding="utf-8")
    (app / "prj.conf").write_text("CONFIG_PSA_CRYPTO=y\n", encoding="utf-8")
    project = load_board_yaml(_write_board(tmp_path, """
        name: test-slots-prj
        som:
          sku: E1M-AEN301
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        security:
          psa:
            persistent_slots: 24
    """))
    assert "CONFIG_MBEDTLS_PSA_KEY_SLOT_COUNT=24" in _slice_alp_conf(
        project, project.cores["m55_hp"])


def test_persistent_slots_contradicting_prj_conf_refused(
    tmp_path: Path,
) -> None:
    """#3217 item: the key-slot line goes through the same prj.conf
    contradiction check as `build:`."""
    app = tmp_path / "m55_he"
    app.mkdir()
    (app / "CMakeLists.txt").write_text("", encoding="utf-8")
    (app / "prj.conf").write_text(
        "CONFIG_MBEDTLS_PSA_KEY_SLOT_COUNT=8\n", encoding="utf-8")
    project = load_board_yaml(_write_board(tmp_path, _AEN301_SECURITY_HAPPY))
    with pytest.raises(OrchestratorError) as excinfo:
        _slice_alp_conf(project, project.cores["m55_he"])
    msg = str(excinfo.value)
    assert "security.psa.persistent_slots" in msg
    assert "CONFIG_MBEDTLS_PSA_KEY_SLOT_COUNT=8" in msg


@pytest.mark.parametrize("prj,clash", [
    ("CONFIG_BUILD_WITH_TFM=n\n", "CONFIG_BUILD_WITH_TFM=n"),
    ("CONFIG_TFM_CMAKE_BUILD_TYPE_RELEASE=y\n",
     "CONFIG_TFM_CMAKE_BUILD_TYPE_RELEASE=y (same Kconfig choice)"),
])
def test_tfm_lines_contradicting_prj_conf_refused(
    tmp_path: Path, prj: str, clash: str,
) -> None:
    """The TF-M lines go through the prj.conf contradiction check too."""
    app = tmp_path / "m55_hp"
    app.mkdir()
    (app / "CMakeLists.txt").write_text("", encoding="utf-8")
    (app / "prj.conf").write_text(prj, encoding="utf-8")
    project = load_board_yaml(_write_board(tmp_path, _AEN301_SECURITY_HAPPY))
    project.boot = {"build_type": "Debug"}
    _tfm_on_ns(project)
    with pytest.raises(OrchestratorError) as excinfo:
        _slice_alp_conf(project, project.cores["m55_hp"])
    msg = str(excinfo.value)
    assert "security.psa.tfm" in msg
    assert clash in msg


def test_persistent_slots_skipped_on_tfm_host(tmp_path: Path) -> None:
    """MBEDTLS_PSA_CRYPTO_C depends on !BUILD_WITH_TFM: a TF-M host never
    gets the key-slot line."""
    project = load_board_yaml(_write_board(tmp_path, _AEN301_SECURITY_HAPPY))
    _tfm_on_ns(project, core="m55_he")
    out = _slice_alp_conf(project, project.cores["m55_he"])
    assert "CONFIG_BUILD_WITH_TFM=y" in out
    assert "MBEDTLS_PSA_KEY_SLOT_COUNT" not in out


# ---- its_storage / ps_storage / attestation_root: refused (#3218) ----


def test_security_psa_its_storage_resolves_then_refused_unwired(
    tmp_path: Path,
) -> None:
    """ITS backing store may reference a SoM memory_map region directly;
    the reference resolves, then the field is refused as not wired."""
    body = """
        name: test-aen301-its-memmap
        som:
          sku: E1M-AEN301
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        security:
          psa:
            its_storage: mram_main
            tfm: false
    """
    with pytest.raises(OrchestratorError) as excinfo:
        load_board_yaml(_write_board(tmp_path, body))
    msg = str(excinfo.value)
    assert "security.psa.its_storage: mram_main" in msg
    assert "not wired" in msg
    assert "#3218" in msg
    assert "does not resolve" not in msg


@pytest.mark.parametrize("root", ["tfm_internal", "optiga_trust_m"])
def test_attestation_root_refused_without_tfm(
    tmp_path: Path, root: str,
) -> None:
    """A non-`none` attestation root needs a secure side.  E1M-V2N101 fits
    the OPTIGA, so the population check passes and this rule decides."""
    path = _write_board(tmp_path, f"""
        name: test-att-no-tfm
        som:
          sku: E1M-V2N101
        cores:
          m33_sm:
            os: zephyr
            app: ./m33_sm
        security:
          psa:
            attestation_root: {root}
            tfm: false
    """)
    with pytest.raises(OrchestratorError) as excinfo:
        load_board_yaml(path)
    msg = str(excinfo.value)
    assert f"attestation_root: {root}" in msg
    assert "`security.psa.tfm` is false" in msg


def test_attestation_root_refused_unwired_with_tfm(tmp_path: Path) -> None:
    """With TF-M on, a non-`none` root is still refused as not wired."""
    from tan.planner.validate import _enforce_psa_fields_wired
    project = load_board_yaml(_write_board(tmp_path, _AEN301_SECURITY_HAPPY))
    _tfm_on_ns(project)
    project.security["psa"]["attestation_root"] = "tfm_internal"
    with pytest.raises(OrchestratorError, match="not wired.*#3218"):
        _enforce_psa_fields_wired(project)


def test_slice_command_no_sysbuild_for_tfm_without_boot(
    tmp_path: Path,
) -> None:
    """TF-M is built from the /ns app image, not a sysbuild image: with no
    `boot:` block the command carries no --sysbuild and no SB_CONF_FILE."""
    from tan.planner.orchestrator import _slice_command
    # E1M-AEN801: a SKU whose board tree exists (AEN301 has none yet).
    project = load_board_yaml(_write_board(tmp_path, """
        name: test-aen801-tfm-cmd
        som:
          sku: E1M-AEN801
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        security:
          psa:
            tfm: false
    """))
    _tfm_on_ns(project)
    from dataclasses import replace
    from tan.planner.buildplan import _slice_build_dir
    slice_ = project.cores["m55_hp"]
    slice_ = replace(slice_, build_dir=_slice_build_dir(Path("build"), slice_))
    cmd = _slice_command(project, slice_, tmp_path)
    assert cmd is not None
    assert "--sysbuild" not in cmd
    assert not any("SB_CONF_FILE" in a for a in cmd)
    assert cmd[cmd.index("-b") + 1].endswith("/ns")
    # No persistent_slots in board.yaml -> the define is still passed, empty,
    # so a count cached by an earlier build in the same dir is cleared.
    assert "-DALP_PSA_KEY_SLOTS=" in cmd


@pytest.mark.parametrize("boot", [False, True])
def test_slice_command_passes_key_slots_to_every_zephyr_slice(
    tmp_path: Path, boot: bool,
) -> None:
    """`persistent_slots` reaches every Zephyr slice as -DALP_PSA_KEY_SLOTS,
    even a core the planner does not see building PSA Crypto, so
    alp_psa_guard.cmake can check it there.  Unprefixed under sysbuild
    too: the guard reads it with zephyr_get(... SYSBUILD LOCAL), and an
    image-prefixed form never reaches it (seen on a real v4.5.0 build)."""
    want = "-DALP_PSA_KEY_SLOTS=24"
    from dataclasses import replace
    from tan.planner.buildplan import _slice_build_dir
    from tan.planner.orchestrator import _slice_command
    app = tmp_path / "m55_hp"
    app.mkdir()
    (app / "CMakeLists.txt").write_text("", encoding="utf-8")
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "dev.pem").write_text("", encoding="utf-8")
    body = (
        "name: test-aen801-slots-cmd\n"
        "som:\n  sku: E1M-AEN801\n"
        "libraries:\n  - name: mbedtls\n    cores: [m55_hp]\n"
        "cores:\n"
        "  m55_hp:\n    os: zephyr\n    app: ./m55_hp\n"
        "  m55_he:\n    os: zephyr\n    app: ./m55_hp\n"
        "security:\n  psa:\n    persistent_slots: 24\n")
    if boot:
        body += ("boot:\n  method: mcuboot\n  signing:\n"
                 "    algorithm: ecdsa_p256\n    key_file: keys/dev.pem\n")
    project = load_board_yaml(_write_board(tmp_path, body))
    for core in ("m55_hp", "m55_he"):
        slice_ = project.cores[core]
        slice_ = replace(slice_,
                         build_dir=_slice_build_dir(Path("build"), slice_))
        cmd = _slice_command(project, slice_, tmp_path)
        assert cmd is not None
        assert want in cmd, (core, cmd)


def test_cli_emit_tfm_conf_and_old_mode_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """`--emit tfm-conf` works; the retired `tfm-sysbuild-conf` mode is an
    argparse error (exit 2)."""
    from tan.planner.cli import main
    path = _write_board(tmp_path, _AEN301_SECURITY_HAPPY)
    assert main(["--input", str(path), "--emit", "tfm-conf"]) == 0
    assert capsys.readouterr().out == ""          # tfm: false -> no lines
    with pytest.raises(SystemExit) as excinfo:
        main(["--input", str(path), "--emit", "tfm-sysbuild-conf"])
    assert excinfo.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_cli_emit_tfm_conf_prints_the_ns_core_lines(tmp_path: Path) -> None:
    """tan's own `emit_artefact` dispatch renders the same lines the `/ns`
    core's alp.conf gets."""
    from tan.planner.cli import emit_artefact
    path = _write_board(tmp_path, _AEN301_SECURITY_HAPPY)
    project = _tfm_on_ns(load_board_yaml(path))
    out = emit_artefact(project, "tfm-conf", board_yaml=path)
    assert "CONFIG_BUILD_WITH_TFM=y" in out
    assert out in _slice_alp_conf(project, project.cores["m55_hp"])


def test_security_psa_its_storage_unknown_reference_rejected(
    tmp_path: Path,
) -> None:
    """Unknown ITS backing-store ref -> OrchestratorError pointing at
    the offending YAML path."""
    body = """
        name: test-aen301-its-bad
        som:
          sku: E1M-AEN301
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        security:
          psa:
            its_storage: nope_not_a_region
            tfm: true
    """
    path = _write_board(tmp_path, body)
    with pytest.raises(OrchestratorError) as excinfo:
        load_board_yaml(path)
    msg = str(excinfo.value)
    assert "security.psa.its_storage" in msg
    assert "nope_not_a_region" in msg


def test_security_psa_ps_storage_unknown_reference_rejected(
    tmp_path: Path,
) -> None:
    """Same rule for ps_storage when set."""
    body = """
        name: test-aen301-ps-bad
        som:
          sku: E1M-AEN301
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        security:
          psa:
            its_storage: mram_main
            ps_storage: definitely_missing
            tfm: true
    """
    path = _write_board(tmp_path, body)
    with pytest.raises(OrchestratorError) as excinfo:
        load_board_yaml(path)
    assert "security.psa.ps_storage" in str(excinfo.value)


def test_security_psa_attestation_optiga_rejected_when_som_lacks_it(
    tmp_path: Path,
) -> None:
    """SoM without OPTIGA Trust M -> attestation_root: optiga_trust_m
    must reject with a helpful message.  Every shipping SKU carries
    OPTIGA, so this test stubs a synthetic E1M-AEN301 preset with the
    secure_element field DNI'd to exercise the rejection path."""
    import tan.planner
    meta = tmp_path / "metadata"
    e1m = meta / "e1m_modules"
    socs_alif = meta / "socs" / "alif" / "ensemble"
    schemas = meta / "schemas"
    for d in (e1m, socs_alif, schemas):
        d.mkdir(parents=True)

    real_meta = REPO / "metadata"
    shutil.copy(real_meta / "schemas" / "board.schema.json",
                schemas / "board.schema.json")
    shutil.copy(real_meta / "schemas" / "som-preset-v2.schema.json",
                schemas / "som-preset-v2.schema.json")
    shutil.copy(real_meta / "schemas" / "soc-spec-v1.schema.json",
                schemas / "soc-spec-v1.schema.json")
    real_soc_dir = real_meta / "socs" / "alif" / "ensemble"
    for soc_f in real_soc_dir.iterdir():
        shutil.copy(soc_f, socs_alif / soc_f.name)

    # Synthetic AEN301 variant with OPTIGA explicitly DNI'd.
    preset = yaml.safe_load(
        (real_meta / "e1m_modules" / "E1M-AEN301.yaml").read_text(encoding="utf-8"))
    preset["on_module"].pop("secure_element", None)
    preset["capabilities"].pop("optiga_trust_m", None)
    (e1m / "E1M-AEN301.yaml").write_text(yaml.safe_dump(preset),
                                          encoding="utf-8")

    board_path = tmp_path / "board.yaml"
    board_path.write_text(textwrap.dedent("""
        name: test-no-optiga
        som:
          sku: E1M-AEN301
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        security:
          psa:
            attestation_root: optiga_trust_m
            tfm: true
    """).lstrip("\n"), encoding="utf-8")

    with pytest.raises(OrchestratorError) as excinfo:
        tan.planner.load_board_yaml(board_path, metadata_root=meta)
    msg = str(excinfo.value)
    assert "attestation_root" in msg
    assert "optiga_trust_m" in msg
    assert "E1M-AEN301" in msg


def test_security_psa_materialise_writes_no_sysbuild_tfm_conf(
    tmp_path: Path,
) -> None:
    """#3217: `_shared_artefacts()` (the single source both the build-plan
    emit and an external materialiser read from) never writes the old
    build/sysbuild/tfm/tfm.conf -- sysbuild never read it.  TF-M rides
    the `/ns` slice's alp.conf instead."""
    path = _write_board(tmp_path, _AEN301_SECURITY_HAPPY)
    project = _tfm_on_ns(load_board_yaml(path))
    build_root = tmp_path / "build"
    shared = dict(_shared_artefacts(project, build_root))

    assert (build_root / "sysbuild" / "tfm" / "tfm.conf") not in shared
    assert not any("tfm" in p.as_posix() for p in shared)


def test_security_psa_build_type_inherits_from_boot(tmp_path: Path) -> None:
    """TF-M build type follows boot.build_type when set."""
    body = """
        name: test-aen301-debug
        som:
          sku: E1M-AEN301
        cores:
          m55_hp:
            os: zephyr
            app: ./m55_hp
        boot:
          method: mcuboot
          build_type: Debug
          signing:
            algorithm: ecdsa_p256
            key_file: keys/dev.pem
        security:
          psa:
            tfm: false
    """
    path = _write_board(tmp_path, body)
    project = _tfm_on_ns(load_board_yaml(path))
    out = emit_tfm_conf(project)
    assert "CONFIG_TFM_CMAKE_BUILD_TYPE_DEBUG=y" in out
    assert _assigned_symbols(out) <= _TFM_DEFINED_SYMBOLS



def test_security_psa_emit_never_names_an_attestation_symbol(
    tmp_path: Path,
) -> None:
    """E1M-V2N101 fits the OPTIGA, but no attestation root is wired
    (#3218): even with one forced in memory past the validator, the TF-M
    lines carry only symbols Zephyr v4.5.0 defines."""
    project = load_board_yaml(_write_board(tmp_path, """
        name: test-v2n101-optiga
        som:
          sku: E1M-V2N101
        cores:
          m33_sm:
            os: zephyr
            app: ./m33_sm
        security:
          psa:
            tfm: false
    """))
    project.security["psa"]["attestation_root"] = "optiga_trust_m"
    out = emit_tfm_conf(_tfm_on_ns(project, core="m33_sm"))
    assert _assigned_symbols(out) <= _TFM_DEFINED_SYMBOLS
    assert "OPTIGA" not in out
