Read AGENTS.md.

Two things in it are easy to miss and expensive to get wrong:

- **All new training uses the UNITE framework, run in PoPunkouterSoftware** (`../PoPunkouterSoftware/docs/unite/tools`); this app only loads the finished brain. Every new policy uses the 131-observation / 28-action role-ordered interface, reads its constants from the contract loader (generated via `PoPunkouterSoftware/docs/unite/tools/emit_contract.py`), trains across the real-Earth envelope (`unite_train.py` / `unite_eval.py`), exports a plain MLP with no normalisation in the graph, passes `verify_policy.py --check --write --require-card`, and publishes to `brains.py` (`--checkpoint`, `--parent`). Authoritative rules: `PoPunkouterSoftware/docs/unite/RULES.md`.
- **Legacy policies are grandfathered.** Policies listed as `legacy` in `agents/registry.json` stay runnable and are never migrated or promoted. Do not reorder observations so an old brain fits a new loader.

If a creature has no contract in `PoPunkouterSoftware/docs/unite/creatures/`, stop and report it. Do not invent one.
