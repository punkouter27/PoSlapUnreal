"""A guest creature in this app's slap arena: the Unitree R1 driven by an UNCHANGED portable UNITE brain.

    training/.venv/Scripts/python.exe training/r1_guest.py --policy <policy.onnx> [--seconds 30]
        [--replay trace.npz] [--json out.json]

What is this app's, and what is the brain's:

* **This app's:** the arena (``training/models[/v<n>]/grandpa_vs_grandpa_arena.xml``, the one ``match.py`` loads by
  default: floor, podium, foot boxes), the role-interface builder below (RoleObs / RoleActionMap: this repo had no
  131-float builder, its brains speak the slap layout), and the MuJoCo loop.
* **The brain's:** the ``.onnx`` + sidecar, read in place (never copied, never re-exported), and the R1 creature +
  contract read from ``<workspace>/PoPunkouterSoftware/docs/unite`` (R26/R27: read, never vendored; R28: no contract,
  no run).

The arena is mounted without its two athletes (and every actuator, contact pair, sensor and key naming them), without
its ``<option>``, and with its ``<default>`` moved into a class the arena's own geoms keep, so the arena's defaults
never leak onto the creature. The creature's contract physics is applied instead and asserted after compile (R15).

Scenario (identical to the other apps' proofs): stand ``--seconds`` at command 0 with a base push every 5 s.
Fall = pelvis below 0.55 x home or |g_z| < 0.3 (R36).

R14: a sidecar that does not match the contract is REFUSED: exit 1, the three hashes logged and written to the json,
the brain never stepped. There is no override. A refused brain still gets the checks that do not run it: the arena
scene is built and its physics asserted, the golden is reproduced, and a ``--replay`` trace's observations are
recomputed (actions are not, since that would mean running the refused brain).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass

import mujoco
import numpy as np

TRAINING = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(TRAINING))
import constants  # noqa: E402  (this repo's physics-version -> models dir)

UNITE = TRAINING.parents[1] / "PoPunkouterSoftware" / "docs" / "unite"
CREATURE = "unitree_r1_a5"
CREATURE_DIR = UNITE / "creatures" / CREATURE
VERIFY = UNITE / "tools" / "verify_policy.py"
ARENA_CHARS = ("grandpa", "grandpa")  # match.py's default pairing
PUSHES = ((0.0, 0.5), (0.5, 0.0), (0.0, -0.5), (-0.5, 0.0))
SPAWN_XY = (-2.0, 0.0)  # on the arena floor, 1.9 m clear of the podium and the foot boxes
DEFAULT_GAIT_PERIOD_S = 0.8
MOVING_COMMAND_THRESHOLD = 0.1
INTEGRATORS = {0: "Euler", 1: "RK4", 2: "implicit", 3: "implicitfast"}
CONES = {0: "pyramidal", 1: "elliptic"}
SOLVERS = {0: "PGS", 1: "CG", 2: "Newton"}
JACOBIANS = {0: "dense", 1: "sparse", 2: "auto"}


class ContractMismatch(RuntimeError):
    """The policy does not match the contract it would drive (R14): refuse, never degrade."""

    def __init__(self, msg: str, status: dict | None = None):
        super().__init__(msg)
        self.status = status or {}


def load_r1_contract() -> dict:
    p = CREATURE_DIR / "contract.json"
    if not p.is_file():
        raise SystemExit(f"no UNITE contract for {CREATURE} at {p}; stop and report (R28)")
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- the role interface (131 in, 28 out)


def quat_to_mat(q) -> np.ndarray:
    w, x, y, z = (float(v) for v in q)
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
            [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
            [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
        ]
    )


def projected_gravity(quat) -> np.ndarray:
    """World (0, 0, -1) in the pelvis frame: R^T g."""
    return quat_to_mat(quat).T @ np.array([0.0, 0.0, -1.0])


@dataclass
class RoleState:
    q: np.ndarray  # joint positions, in the order the interface was built with
    dq: np.ndarray
    imu_quat: np.ndarray  # (w, x, y, z), pelvis in world
    gyro: np.ndarray  # free-joint angular velocity, body frame


class RoleObs:
    """131 floats in contract.roles.canonical_order; masked roles exactly 0 (R6/R8)."""

    def __init__(self, contract: dict, joint_names: Sequence[str], gait_period_s: float = DEFAULT_GAIT_PERIOD_S):
        self.roles = list(contract["roles"]["canonical_order"])
        self.mask = np.asarray(contract["roles"]["mask"], dtype=np.float64)
        self.slots = {
            s["name"]: (int(s["start"]), int(s["size"]), float(s["scale"])) for s in contract["observation"]["slots"]
        }
        self.n_obs = int(contract["observation"]["n_obs"])
        onehot_size = int(contract["roles"]["morphology_onehot_size"])
        self.onehot = np.zeros(onehot_size)
        self.onehot[int(contract["roles"]["morphology_id"])] = 1.0
        self.gait_period_s = float(gait_period_s)
        index = {n: i for i, n in enumerate(joint_names)}
        self.joint_of_role = np.full(len(self.roles), -1)
        self.default_of_role = np.zeros(len(self.roles))
        for j in contract["morphology"]["joints"]:
            if j.get("role") in self.roles and j["name"] in index:
                r = self.roles.index(j["role"])
                self.joint_of_role[r] = index[j["name"]]
                self.default_of_role[r] = float(j.get("default") or 0.0)
        self.live = (self.mask != 0) & (self.joint_of_role >= 0)

    def build(self, s: RoleState, prev_action, command=(0.0, 0.0, 0.0), t: float = 0.0, phase: float | None = None):
        n = len(self.roles)
        pos, vel, act = np.zeros(n), np.zeros(n), np.zeros(n)
        j = self.joint_of_role[self.live]
        pos[self.live] = np.asarray(s.q, np.float64)[j] - self.default_of_role[self.live]
        vel[self.live] = np.asarray(s.dq, np.float64)[j]
        act[self.live] = np.asarray(prev_action, np.float64).reshape(-1)[self.live]
        cmd = np.asarray(command, np.float64).reshape(3)
        if float(np.linalg.norm(cmd)) >= MOVING_COMMAND_THRESHOLD:
            p = (t / self.gait_period_s) % 1.0 if phase is None else float(phase)
            gait = np.array([math.sin(2 * math.pi * p), math.cos(2 * math.pi * p)])
        else:
            gait = np.zeros(2)
        blocks = {
            "joint_pos_rel": pos,
            "joint_vel": vel,
            "prev_action": act,
            "base_ang_vel": np.asarray(s.gyro, np.float64).reshape(3),
            "projected_gravity": projected_gravity(s.imu_quat),
            "velocity_commands": cmd,
            "gait_phase": gait,
            "role_mask": self.mask,
            "morphology_onehot": self.onehot,
        }
        obs = np.zeros(self.n_obs, np.float32)
        for name, values in blocks.items():
            start, size, scale = self.slots[name]
            if len(values) != size:
                raise ValueError(f"slot {name}: built {len(values)} values, contract says {size}")
            obs[start : start + size] = values * scale
        return obs


class RoleActionMap:
    """28 raw role actions -> joint targets: clip(default + a * action_scale, soft lo, soft hi) (R7).

    No clip on ``a`` itself; masked roles and joints without a role are PD-held at their default."""

    def __init__(self, contract: dict, joint_names: Sequence[str]):
        roles = list(contract["roles"]["canonical_order"])
        mask = np.asarray(contract["roles"]["mask"])
        factor = float(contract["action"]["soft_limit_factor"])
        index = {n: i for i, n in enumerate(joint_names)}
        nj = len(joint_names)
        self.n_roles = len(roles)
        self.default, self.scale = np.zeros(nj), np.zeros(nj)
        self.lo, self.hi = np.zeros(nj), np.zeros(nj)
        self.role_idx, self.joint_idx = [], []
        for j in contract["morphology"]["joints"]:
            i = index[j["name"]]
            self.default[i] = float(j.get("default") or 0.0)
            self.scale[i] = float(j["action_scale"])
            lo, hi = (float(x) for x in j["range"])
            mid, half = 0.5 * (lo + hi), 0.5 * (hi - lo) * factor
            self.lo[i], self.hi[i] = mid - half, mid + half
            r = j.get("role")
            if r in roles and mask[roles.index(r)]:
                self.role_idx.append(roles.index(r))
                self.joint_idx.append(i)
        self.role_idx, self.joint_idx = np.array(self.role_idx), np.array(self.joint_idx)

    def targets(self, action) -> np.ndarray:
        a = np.asarray(action, np.float64).reshape(-1)
        if a.shape[0] != self.n_roles:
            raise ValueError(f"action has {a.shape[0]} values, the role interface wants {self.n_roles}")
        q = self.default.copy()
        ji = self.joint_idx
        q[ji] = np.clip(self.default[ji] + a[self.role_idx] * self.scale[ji], self.lo[ji], self.hi[ji])
        return q


def sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_sidecar(policy: pathlib.Path) -> dict:
    p = policy.with_suffix(".json")
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def sidecar_problems(policy: pathlib.Path, contract: dict) -> tuple[list[str], bool]:
    """R10/R13/R14: what stops this brain from loading here. Returns (problems, foreign)."""
    sc = read_sidecar(policy)
    if not sc:
        return [f"{policy.name} has no sidecar {policy.with_suffix('.json').name} (R10)"], False
    foreign = bool(sc.get("creature")) and sc["creature"] != contract["creature"]
    problems = [
        f"sidecar is missing {k}"
        for k in ("interface_sha256", "morphology_sha256", "physics_sha256", "policy_sha256")
        if not sc.get(k)
    ]
    keys = ("interface_sha256",) if foreign else ("interface_sha256", "morphology_sha256", "physics_sha256")
    for k in keys:
        if sc.get(k) and sc[k] != contract["hashes"][k]:
            problems.append(f"sidecar {k} {sc[k][:16]}... != contract {contract['hashes'][k][:16]}...")
    if sc.get("policy_sha256") and sc["policy_sha256"] != sha256_file(policy):
        problems.append("sidecar policy_sha256 does not match the onnx")
    for k, want in (("n_obs", contract["observation"]["n_obs"]), ("n_action", contract["action"]["n_action"])):
        if int(sc.get(k, -1)) != int(want):
            problems.append(f"sidecar {k} {sc.get(k)} != contract {want}")
    return problems, foreign


class Onnx:
    def __init__(self, path: pathlib.Path):
        import onnxruntime as ort

        self.session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.num_obs = int(self.session.get_inputs()[0].shape[-1])
        self.num_actions = int(self.session.get_outputs()[0].shape[-1])

    def act(self, obs) -> np.ndarray:
        out = self.session.run(None, {self.input_name: np.asarray(obs, np.float32).reshape(1, -1)})[0]
        return np.asarray(out, np.float32).reshape(-1)


def load_brain(policy: pathlib.Path, contract: dict) -> tuple[Onnx, dict]:
    nn = Onnx(policy)
    want = (int(contract["observation"]["n_obs"]), int(contract["action"]["n_action"]))
    if (nn.num_obs, nn.num_actions) != want:
        raise ContractMismatch(f"policy io {nn.num_obs}->{nn.num_actions} is not the role interface {want}")
    problems, foreign = sidecar_problems(policy, contract)
    sc = read_sidecar(policy)
    status = {
        "r14": "REFUSED" if problems else "OK",
        "problems": problems,
        "foreign": foreign,
        "trained_for": sc.get("creature"),
        "hashes": {
            k: {"sidecar": sc.get(k), "contract": contract["hashes"][k]}
            for k in ("interface_sha256", "morphology_sha256", "physics_sha256")
        },
    }
    if problems:
        print("policy incompatible (R14):")
        for k, v in status["hashes"].items():
            print(f"  {k}: sidecar {str(v['sidecar'])[:16]}  contract {v['contract'][:16]}")
        for p in problems:
            print(f"  - {p}")
        raise ContractMismatch(problems[0], status)
    return nn, status


# ---------------------------------------------------------------- the host scene: this app's arena + the creature


def arena_path() -> pathlib.Path:
    return constants.models_dir() / f"{ARENA_CHARS[0]}_vs_{ARENA_CHARS[1]}_arena.xml"


def guest_arena(src: pathlib.Path, out: pathlib.Path) -> dict:
    """The arena without its athletes, its <option>, and with its <default> moved into class slap_arena."""
    tree = ET.parse(src)
    root = tree.getroot()
    stripped = {"option": 0, "bodies": [], "refs": 0}
    for opt in root.findall("option"):
        root.remove(opt)
        stripped["option"] += 1
    world = root.find("worldbody")
    gone: set[str] = set()
    for body in world.findall("body"):
        gone |= {e.get("name") for e in body.iter() if e.get("name")}
        stripped["bodies"].append(body.get("name"))
        world.remove(body)
    ref_attrs = ("joint", "geom1", "geom2", "body1", "body2", "objname", "site", "body", "actuator", "joint1", "joint2")
    for section in ("actuator", "contact", "sensor", "equality", "tendon", "keyframe"):
        for sec in root.findall(section):
            for el in list(sec):
                if section == "keyframe" or any(el.get(a) in gone for a in ref_attrs) or el.get("name") in gone:
                    sec.remove(el)
                    stripped["refs"] += 1
            if len(sec) == 0:
                root.remove(sec)
    for dflt in root.findall("default"):
        if dflt.get("class") is None:
            dflt.set("class", "slap_arena")
            wrapper = ET.Element("default")
            idx = list(root).index(dflt)
            root.remove(dflt)
            wrapper.append(dflt)
            root.insert(idx, wrapper)
    for g in world.findall("geom"):
        if g.get("class") is None:
            g.set("class", "slap_arena")
    tree.write(out, encoding="unicode")
    stripped["kept_world"] = [f"{e.tag}:{e.get('name')}" for e in world]
    return stripped


def host_xml(contract: dict, arena: pathlib.Path) -> str:
    o = contract["physics"]["option"]
    joints = {j["name"]: j for j in contract["morphology"]["joints"]}
    morph = contract["morphology"]
    root_z = float(morph["bodies"][morph["root_body"]]["pos"][2])
    key = []
    for n in morph["qpos_names"]:
        if n.endswith("]"):
            k = int(n[-2])
            key.append({0: SPAWN_XY[0], 1: SPAWN_XY[1], 2: root_z, 3: 1.0}.get(k, 0.0))
        else:
            key.append(float(joints[n].get("default") or 0.0))
    v = lambda xs: " ".join(f"{x:g}" for x in xs)
    return f"""<mujoco model="slap_arena_with_{CREATURE}">
  <compiler angle="radian" autolimits="true"/>
  <include file="{arena.as_posix()}"/>
  <include file="{(CREATURE_DIR / "creature.xml").as_posix()}"/>
  <option timestep="{o["timestep"]:g}" integrator="{INTEGRATORS[int(o["integrator"])]}" cone="{CONES[int(o["cone"])]}"
    solver="{SOLVERS[int(o["solver"])]}" jacobian="{JACOBIANS[int(o["jacobian"])]}" iterations="{int(o["iterations"])}"
    ls_iterations="{int(o["ls_iterations"])}" impratio="{o["impratio"]:g}" tolerance="{o["tolerance"]:g}"
    gravity="{v(o["gravity"])}" o_solref="{v(o["o_solref"])}" o_solimp="{v(o["o_solimp"])}"
    o_friction="{v(o["o_friction"])}"/>
  <keyframe><key name="home" qpos="{" ".join(f"{x:.6g}" for x in key)}"/></keyframe>
</mujoco>
"""


def assert_physics(m: mujoco.MjModel, contract: dict) -> dict:
    """R15/R19: the contract's solver settings and body survived the include. Raises on any difference."""
    o, ph = contract["physics"]["option"], contract["physics"]
    got = {
        "timestep": m.opt.timestep,
        "integrator": int(m.opt.integrator),
        "cone": int(m.opt.cone),
        "solver": int(m.opt.solver),
        "jacobian": int(m.opt.jacobian),
        "iterations": int(m.opt.iterations),
        "ls_iterations": int(m.opt.ls_iterations),
        "impratio": m.opt.impratio,
        "tolerance": m.opt.tolerance,
        "gravity": list(m.opt.gravity),
    }
    for k, val in got.items():
        want = o[k]
        bad = (
            any(abs(a - b) > 1e-12 for a, b in zip(val, want))
            if isinstance(val, list)
            else abs(float(val) - float(want)) > 1e-12
        )
        if bad:
            raise SystemExit(f"R15: model {k} = {val}, contract says {want}")
    if abs(m.opt.timestep * int(ph["decimation"]) - float(ph["control_dt"])) > 1e-12:
        raise SystemExit("R19: timestep x decimation != control_dt")
    worst = 0.0
    for name, b in contract["morphology"]["bodies"].items():
        bid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, name)
        if bid < 0:
            raise SystemExit(f"R15: creature body {name} missing from the host model")
        worst = max(worst, abs(float(m.body_mass[bid]) - float(b["mass"])))
    for j in contract["morphology"]["joints"]:
        jid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, j["name"])
        if np.abs(m.jnt_range[jid] - np.asarray(j["range"])).max() > 1e-6:
            raise SystemExit(f"R15: joint {j['name']} range {m.jnt_range[jid]} != contract {j['range']}")
        if np.abs(m.jnt_axis[jid] - np.asarray(j["axis"])).max() > 1e-6:
            raise SystemExit(f"R15: joint {j['name']} axis {m.jnt_axis[jid]} != contract {j['axis']}")
    if worst > 1e-6:
        raise SystemExit(f"R15: a body mass differs from the contract by {worst}")
    return {**got, "body_mass_max_abs_diff": worst}


def free_joint_matches_standalone(m: mujoco.MjModel) -> dict:
    """R15 'free-joint damping/armature': same values as the creature's own UNITE scene (read in place)."""
    ref = mujoco.MjModel.from_xml_path(str(CREATURE_DIR / "scene.xml"))
    out = {}
    for name in ("floating_base_joint",):
        a = m.jnt_dofadr[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, name)]
        b = ref.jnt_dofadr[mujoco.mj_name2id(ref, mujoco.mjtObj.mjOBJ_JOINT, name)]
        for f in ("dof_damping", "dof_armature", "dof_frictionloss"):
            x, y = getattr(m, f)[a : a + 6], getattr(ref, f)[b : b + 6]
            if not np.array_equal(x, y):
                raise SystemExit(f"R15: {name} {f} {x} != creature scene {y}")
            out[f] = [float(v) for v in x]
    return out


def build_model(contract: dict) -> tuple[mujoco.MjModel, dict]:
    src = arena_path()
    with tempfile.TemporaryDirectory() as td:
        arena = pathlib.Path(td) / "arena_guest.xml"
        stripped = guest_arena(src, arena)
        xml = pathlib.Path(td) / "host.xml"
        xml.write_text(host_xml(contract, arena), encoding="utf-8")
        m = mujoco.MjModel.from_xml_path(str(xml))
    stripped["arena"] = src.relative_to(TRAINING.parent).as_posix()
    return m, stripped


# ---------------------------------------------------------------- run, replay, verify


def joint_tables(m, names):
    ids = [mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, n) for n in names]
    return np.array([m.jnt_qposadr[i] for i in ids]), np.array([m.jnt_dofadr[i] for i in ids])


def gait_period(policy: pathlib.Path) -> float:
    return float(read_sidecar(policy).get("gait_period_s") or DEFAULT_GAIT_PERIOD_S)


def scene_check(c: dict) -> tuple[mujoco.MjModel, mujoco.MjData, dict]:
    """Build the arena + R1 host, assert R15, and check the spawn is clear (nothing but the floor touches the R1)."""
    m, stripped = build_model(c)
    physics = assert_physics(m, c)
    free = free_joint_matches_standalone(m)
    d = mujoco.MjData(m)
    mujoco.mj_resetDataKeyframe(m, d, 0)
    mujoco.mj_forward(m, d)
    robot = {mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, b) for b in c["morphology"]["bodies"]}
    floor = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_GEOM, "floor")
    touching = sorted(
        {
            (m.geom(x.geom1).name or str(x.geom1), m.geom(x.geom2).name or str(x.geom2))
            for x in d.contact[: d.ncon]
            if floor not in (x.geom1, x.geom2) and not {m.geom_bodyid[x.geom1], m.geom_bodyid[x.geom2]} <= robot
        }
    )
    if touching:
        raise SystemExit(f"spawn not clear: the R1 touches {touching}")
    floor_info = {
        "friction": [float(x) for x in m.geom_friction[floor]],
        "condim": int(m.geom_condim[floor]),
        "priority": int(m.geom_priority[floor]),
        "solref": [float(x) for x in m.geom_solref[floor]],
        "solimp": [float(x) for x in m.geom_solimp[floor]],
    }
    return (
        m,
        d,
        {
            "mujoco": mujoco.__version__,
            "contract_mujoco": c["physics"]["mujoco"],
            "scene": f"{stripped['arena']} (athletes, their actuators/pairs/sensors/keys and <option> stripped; "
            "<default> scoped to class slap_arena) + UNITE unitree_r1_a5 creature.xml by path",
            "stripped": stripped,
            "spawn_xy": list(SPAWN_XY),
            "spawn_clear": True,
            "physics_asserted": physics,
            "free_joint": free,
            "floor": floor_info,
        },
    )


def run(policy: pathlib.Path, seconds: float) -> dict:
    c = load_r1_contract()
    nn, status = load_brain(policy, c)
    m, d, scene = scene_check(c)
    names = [j["name"] for j in c["morphology"]["joints"]]
    obs_b, act_m = RoleObs(c, names, gait_period(policy)), RoleActionMap(c, names)
    qadr, vadr = joint_tables(m, names)
    fj = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, "floating_base_joint")
    rq, rv = int(m.jnt_qposadr[fj]), int(m.jnt_dofadr[fj])
    act_ids = np.array(
        [mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, j["actuator"]) for j in c["morphology"]["joints"]]
    )
    dec, dt = int(c["physics"]["decimation"]), float(c["physics"]["control_dt"])
    home_z = float(d.qpos[rq + 2])
    xy0 = d.qpos[rq : rq + 2].copy()
    prev = np.zeros(act_m.n_roles, np.float32)
    cmd = (0.0, 0.0, 0.0)
    falls, fallen, worst_tilt = 0, False, 0.0
    steps, every = int(round(seconds / dt)), int(round(5.0 / dt))
    for k in range(steps):
        if k > 0 and k % every == 0:
            dv = PUSHES[(k // every - 1) % len(PUSHES)]
            d.qvel[rv] += dv[0]
            d.qvel[rv + 1] += dv[1]
        s = RoleState(
            d.qpos[qadr].copy(), d.qvel[vadr].copy(), d.qpos[rq + 3 : rq + 7].copy(), d.qvel[rv + 3 : rv + 6].copy()
        )
        a = nn.act(obs_b.build(s, prev, cmd, k * dt))
        d.ctrl[act_ids] = act_m.targets(a)
        for _ in range(dec):
            mujoco.mj_step(m, d)
        prev = a
        g = projected_gravity(d.qpos[rq + 3 : rq + 7])
        worst_tilt = max(worst_tilt, float(np.degrees(np.arccos(np.clip(-g[2], -1, 1)))))
        down = d.qpos[rq + 2] < 0.55 * home_z or abs(g[2]) < 0.3
        if down and not fallen:
            falls += 1
        fallen = bool(down)
    return {
        "app": "PoSlapUnreal",
        "runtime": "training/r1_guest.py (RoleObs, RoleActionMap, sidecar_problems) + mujoco + onnxruntime CPU",
        **scene,
        "policy": str(policy),
        "policy_sha256": sha256_file(policy),
        "sidecar": status,
        "trained_for": status["trained_for"],
        "foreign": status["foreign"],
        "seconds": seconds,
        "pushes_mps": [list(p) for p in PUSHES],
        "falls": falls,
        "standing_at_end": not fallen,
        "height_start_end": [round(home_z, 3), round(float(d.qpos[rq + 2]), 3)],
        "worst_tilt_deg": round(worst_tilt, 2),
        "drift_m": round(float(np.linalg.norm(d.qpos[rq : rq + 2] - xy0)), 3),
    }


def replay(policy: pathlib.Path, trace: pathlib.Path, nn: Onnx | None) -> dict:
    """Another app's recorded sensor stream -> this app's 131 floats -> the same 28 actions.

    ``nn`` None (a refused brain): observations only; the brain is not run."""
    c = load_r1_contract()
    z = np.load(trace)
    names = [str(n) for n in z["joint_names"]]
    obs_b = RoleObs(c, names, gait_period(policy))
    cmds = z["cmd"] if "cmd" in z.files else np.zeros((z["obs"].shape[0], 3))
    obs_err = act_err = 0.0
    for i in range(z["obs"].shape[0]):
        s = RoleState(z["q"][i], z["dq"][i], z["quat"][i], z["gyro"][i])
        obs = obs_b.build(s, z["prev"][i], cmds[i], float(z["t"][i]))
        obs_err = max(obs_err, float(np.abs(obs - z["obs"][i]).max()))
        if nn is not None:
            act_err = max(act_err, float(np.abs(nn.act(obs) - z["act"][i]).max()))
    return {
        "trace": str(trace),
        "replayed_steps": int(z["obs"].shape[0]),
        "max_obs_diff": obs_err,
        "max_action_diff": act_err if nn is not None else None,
        "actions": "compared" if nn is not None else "not run: brain refused (R14)",
        "identical_to_1e-5": bool(obs_err <= 1e-5 and (nn is None or act_err <= 1e-5)),
    }


def golden_max_diff(contract: dict | None = None) -> float:
    """Reproduce the creature's golden_role_obs.npz with this builder; returns the max abs deviation."""
    c = contract or load_r1_contract()
    z = np.load(CREATURE_DIR / "golden_role_obs.npz")
    if str(z["interface_sha256_16"][0]) != c["hashes"]["interface_sha256_16"]:
        raise ContractMismatch("golden was written against another interface")
    names = [j["name"] for j in c["morphology"]["joints"]]
    b = RoleObs(c, names)
    worst = 0.0
    for i in range(z["obs"].shape[0]):
        jp, jv = json.loads(str(z["joint_pos_json"][i])), json.loads(str(z["joint_vel_json"][i]))
        s = RoleState(
            np.array([jp.get(n, 0.0) for n in names]),
            np.array([jv.get(n, 0.0) for n in names]),
            z["pelvis_quat"][i],
            z["pelvis_angvel"][i],
        )
        obs = b.build(s, z["prev_action"][i], z["command"][i], phase=float(z["gait_phase"][i]))
        worst = max(worst, float(np.abs(obs - z["obs"][i]).max()))
    return worst


def verify_portable(policy: pathlib.Path) -> dict:
    """UNITE's own loader check, shelled out (R26 allows a local shell-out, never an import)."""
    if not VERIFY.is_file():
        return {"exit": None, "output": [f"{VERIFY} not found"]}
    cmd = [sys.executable, str(VERIFY), str(policy), "--creature", CREATURE, "--verify-sidecar", "--require-portable"]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    return {"exit": r.returncode, "output": (r.stdout + r.stderr).strip().splitlines()[-8:]}


def main() -> int:
    ap = argparse.ArgumentParser(description="Drive the UNITE R1 in this app's arena with an unchanged brain")
    ap.add_argument("--policy", required=True, type=pathlib.Path)
    ap.add_argument("--seconds", type=float, default=30.0)
    ap.add_argument("--replay", type=pathlib.Path, help="trace.npz recorded by another app")
    ap.add_argument("--json", type=pathlib.Path)
    a = ap.parse_args()
    policy = a.policy.resolve()
    try:
        res = run(policy, a.seconds)
        if a.replay:
            res["replay"] = replay(policy, a.replay.resolve(), Onnx(policy))
    except ContractMismatch as exc:
        print(f"REFUSED: {exc}")
        _, _, scene = scene_check(load_r1_contract())
        res = {
            "app": "PoSlapUnreal",
            "policy": str(policy),
            "policy_sha256": sha256_file(policy),
            "refused": f"policy incompatible (R14): {exc}",
            "sidecar": exc.status,
            "foreign": exc.status.get("foreign"),
            "trained_for": exc.status.get("trained_for"),
            "seconds": a.seconds,
            "falls": None,
            "brain_stepped": False,
            **scene,
        }
        if a.replay:
            res["replay"] = replay(policy, a.replay.resolve(), None)
    res["golden_role_obs_max_diff"] = golden_max_diff()
    res["verify_portable"] = verify_portable(policy)
    print(json.dumps(res, indent=2))
    if a.json:
        a.json.parent.mkdir(parents=True, exist_ok=True)
        a.json.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    ok = "refused" not in res and res["falls"] == 0 and res.get("replay", {}).get("identical_to_1e-5", True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
