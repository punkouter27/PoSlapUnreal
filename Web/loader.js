// Loads one matchup's arena, both corners' fingerprints, cards and brains; shared by the page and the Node check.
import { Match, OBS } from "./sim.js";

// UNITE v3 portable brains (unite/brains/<name>/policy.onnx, R52): verified 4-file packages fetched from the shared
// UNITE brain store (unitree_r1_a5, 131 obs -> 28 actions, padded cleanly to each athlete's 30-DoF actuator vector).
export const MATCHUPS = {
  gg: { name: "Grandpa vs Grandpa", xml: "grandpa_vs_grandpa_arena.xml", defenderRole: -1,
        corners: [{ prefix: "red_", char: "grandpa", brain: "r1_stand_v5_portable" }, { prefix: "blue_", char: "grandpa", brain: "r1_stand_v5_portable" }] },
  kk: { name: "Kim vs Kim", xml: "kim_vs_kim_arena.xml", defenderRole: -1,
        corners: [{ prefix: "red_", char: "kim", brain: "r1_walk_v12_portable" }, { prefix: "blue_", char: "kim", brain: "r1_walk_v12_portable" }] },
  gk: { name: "Grandpa vs Kim", xml: "grandpa_vs_kim_arena.xml", defenderRole: -1,
        corners: [{ prefix: "red_", char: "grandpa", brain: "r1_stand_v5_portable" }, { prefix: "blue_", char: "kim", brain: "r1_walk_v12_portable" }] },
  kg: { name: "Kim vs Grandpa", xml: "kim_vs_grandpa_arena.xml", defenderRole: -1,
        corners: [{ prefix: "red_", char: "kim", brain: "r1_walk_v12_portable" }, { prefix: "blue_", char: "grandpa", brain: "r1_stand_v5_portable" }] },
  // physics 4 / rules 2: models/v4/ bodies with portable UNITE v3 brains. Not the default pairing.
  gk4: { name: "Grandpa vs Kim (physics 4)", dir: "v4/", xml: "grandpa_vs_kim_arena.xml", defenderRole: -1,
        corners: [{ prefix: "red_", char: "grandpa", brain: "r1_stand_v5_portable" }, { prefix: "blue_", char: "kim", brain: "r1_walk_v12_portable" }] },
};
// the key of a pairing: each corner's character initial, red first ("gk" = Grandpa red, Kim blue); null = not on this page
export const matchupKey = (red, blue) => Object.keys(MATCHUPS).find(k => !MATCHUPS[k].dir && MATCHUPS[k].corners[0].char === red && MATCHUPS[k].corners[1].char === blue) ?? null;

// inference latency of the last 60 decisions, both corners (the overlay shows the mean)
export const TELEMETRY = { inferMs: [] };
const IN_BROWSER = typeof window !== "undefined";

export async function loadMatch(mj, ort, get, emit, key = "gg") {
  const mu = MATCHUPS[key];
  const m = mj.MjModel.from_xml_string(await get(`data/models/${mu.dir ?? ""}${mu.xml}`, "text"));
  const fps = await Promise.all(mu.corners.map(c => get(`data/models/${mu.dir ?? ""}${c.char}_fingerprint.json`, "json")));
  const o = fps[0].option;   // Unreal's options (the red corner's fingerprint): the XML drops solver and iterations
  m.opt.timestep = o.timestep; m.opt.integrator = o.integrator; m.opt.solver = o.solver; m.opt.iterations = o.iterations;
  m.opt.gravity.set(o.gravity);
  const d = new mj.MjData(m);
  const corners = await Promise.all(mu.corners.map(async (c, i) => {
    const s = await ort.InferenceSession.create(await get(`unite/brains/${c.brain}/policy.onnx`, "bytes"));
    const n = s.inputNames[0], out = s.outputNames[0];
    // UNITE v3 unitree_r1_a5 brains take [1, 131] -> [1, 28]; pad cleanly to the athlete's joint count when narrower.
    const nIn = Number(s.inputMetadata?.[0]?.shape?.[1]) || 131;
    const nAct = fps[i].joint_order.length;
    // the diagnostics overlay (TAB): each decision's inference time (display only, the actions are untouched)
    const policy = async obs => {
      const t0 = performance.now();
      const r = await s.run({ [n]: new ort.Tensor("float32", obs.subarray(0, nIn), [1, nIn]) });
      policy.lastMs = performance.now() - t0;
      if (r.value) policy.lastValue = r.value.data[0];
      TELEMETRY.inferMs.push(policy.lastMs);
      if (TELEMETRY.inferMs.length > 60) TELEMETRY.inferMs.shift();
      policy.decisions = (policy.decisions || 0) + 1;
      const raw = r[out].data;
      const act = raw.length >= nAct ? raw : (() => { const p = new Float32Array(nAct); p.set(raw); return p; })();
      // proof in the console that the trained policy itself drives this corner, here in the page (not a recording):
      // the first decision of each corner, then one line per 3000 decisions (a minute of play)
      if (IN_BROWSER && (policy.decisions === 1 || policy.decisions % 3000 === 0)) {
        const finite = Array.from(raw).every(Number.isFinite);
        console.info(`[policy] unite/brains/${c.brain}/policy.onnx (${c.prefix.replace("_", "")} corner) inference in the browser ` +
          `(onnxruntime-web, wasm): obs[1,${nIn}] -> action[1,${raw.length}] in ${policy.lastMs.toFixed(2)} ms, ` +
          `decision ${policy.decisions}, actions ${finite ? "finite" : "NOT finite"}`);
      }
      return act;
    };
    policy.nIn = Math.min(nIn, OBS);
    policy.brain = c.brain;
    return { ...c, fp: fps[i], card: await get(`data/characters/${c.char}.json`, "json"), policy };
  }));
  return { m, d, matchup: mu, match: new Match(mj, m, d, corners, emit, mu.defenderRole) };
}
