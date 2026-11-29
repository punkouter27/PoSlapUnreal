"""The UNITE R1 guest runtime (training/r1_guest.py): golden parity and R14 refusal. Skips without the UNITE dir."""

import json

import pytest
import r1_guest

pytestmark = pytest.mark.skipif(
    not (r1_guest.CREATURE_DIR / "contract.json").is_file(), reason="no PoPunkouterSoftware/docs/unite beside this repo"
)


def test_golden_role_obs_reproduced():
    assert r1_guest.golden_max_diff() <= 1e-5


def _sidecar(tmp_path, contract, **override):
    onnx = tmp_path / "policy.onnx"
    onnx.write_bytes(b"not a real graph")
    sc = {
        "creature": contract["creature"],
        "n_obs": contract["observation"]["n_obs"],
        "n_action": contract["action"]["n_action"],
        "policy_sha256": r1_guest.sha256_file(onnx),
        **{k: contract["hashes"][k] for k in ("interface_sha256", "morphology_sha256", "physics_sha256")},
        **override,
    }
    onnx.with_suffix(".json").write_text(json.dumps(sc), encoding="utf-8")
    return onnx


def test_matching_sidecar_loads(tmp_path):
    c = r1_guest.load_r1_contract()
    assert r1_guest.sidecar_problems(_sidecar(tmp_path, c), c) == ([], False)


@pytest.mark.parametrize("key", ["interface_sha256", "morphology_sha256", "physics_sha256"])
def test_corrupt_sidecar_is_refused(tmp_path, key):
    c = r1_guest.load_r1_contract()
    problems, _ = r1_guest.sidecar_problems(_sidecar(tmp_path, c, **{key: "0" * 64}), c)
    assert any(key in p for p in problems)


def test_arena_guest_scene_compiles_with_contract_physics():
    c = r1_guest.load_r1_contract()
    m, stripped = r1_guest.build_model(c)
    r1_guest.assert_physics(m, c)
    r1_guest.free_joint_matches_standalone(m)
    assert stripped["option"] == 1 and stripped["bodies"]
