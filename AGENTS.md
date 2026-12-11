# PoSlapUnreal — Agent Guide

Unreal Engine 5.8 + MuJoCo 4.1.0 (URLab) + browser port (`Web/`, deployed to Azure Static Web App `poslap-arena`). Chaos physics is disabled; MuJoCo steps all physics while UE5/Web render.

## Core Rules
- **Git:** Work on `master` only. Never commit `Saved/`, `Intermediate/`, `Binaries/`, `Plugins/UnrealRoboticsLab/`, `.venv/`, or `Web/dist/`.
- **No local training (UNITE owner rule):** All new RL models and behaviours are trained centrally in `../PoPunkouterSoftware/docs/unite` (`unite_train.py` / `unite_eval.py`, tracked on `/global/training`), never in this repo. This repo only loads finished UNITE brains unchanged (`--verify-sidecar --require-portable`) and refuses hash mismatches (R14).
- **UNITE v3 brains & contracts:** Follow `../PoPunkouterSoftware/docs/unite/RULES.md` and `docs/AGENTS-SECTION.md`. Deployed UNITE models and brains are physically copied into this repo (`unite/models/<id>/`, `unite/brains/<brain>/`, by PoPunkouterSoftware Step 6 only) and run from those copies, never from `../PoPunkouterSoftware` (UNITE R26/R27, owner 2026-12-08); never hand-edit the copies or import UNITE code. Never invent missing creature contracts (`unitree_r1_a5` adopted in `contracts.lock.json` -> `Source/PoSlapUnreal/Unite/`). All `.onnx` models live in `unite/brains/` as 4-file portable UNITE packages (`world.json`, `agents/registry.json`).
- **Three-engine parity:** `tools/constants.py` + `data/rules.json` generate `Source/PoSlapUnreal/SlapShared.gen.h` and `Web/shared.gen.js` via `tools/gen_constants.py` (`--check` in CI).
- **Concurrency & agent rules:** Close Unreal Editor before commandlets or heavy GPU jobs; never test against live. Only run tests related to recently changed functionality — never run ALL tests. Always ask 3 follow-up questions on the work just done. Any answer over 100 words must include a simple TL;DR of 20 words or less.

## Verify & Docs
- `uv run --no-project --python 3.12 --with-requirements tools/requirements.txt ruff check .`, `pytest <changed> -q`, `scripts\verify_all.ps1 [-Unreal]`.
- Docs: `docs/AGENTS_REFERENCE.md`, `README.md`, `docs/BRAIN_IO.md`, `docs/reward_config.md`.
