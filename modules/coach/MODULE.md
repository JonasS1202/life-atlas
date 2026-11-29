# Built-in Capability: Atlas Sport-Coach (`coach`)

Atlas Sport-Coach (cycling, running, and strength) is a **built-in core capability** shipped with `life-atlas` (no
separate install required; `--modules coach` remains accepted by `atlas.py init` for backwards compatibility). It stays
completely **dormant (0 prompt tokens)** until `brain/coach/profile.md` is populated or the user triggers `/atlas-coach`
or sports coaching queries. If a user removes `brain/coach/` to opt out, `/atlas-update` (`core-apply`) respects the
opt-out and will not recreate `brain/coach/`.

## What it provides

| Part | Where | Purpose |
|---|---|---|
| Skill `/atlas-coach` | `brain/_atlas/skills/atlas-coach/` | Entry point for coaching chats (also routed via natural language in `atlas_hook.py`) |
| Procedure `coach` | `brain/_atlas/procedures/coach.md` | Workflow for connector onboarding, 2-stage capability coaching, ride check-ins, macro periodization, 14-day planning, and `.zwo`/`.fit` export |
| Coach Hub | `brain/coach/README.md` | Index of athlete profile, playbook, readiness, macro plan, 5-epoch curves, activity log, and workouts |
| Athlete Profile | `brain/coach/profile.md` | Adaptive depth (`auto \| simple \| standard \| pro`), neutral placeholders until configured, `working_cp_w` / TTL anchor, `coach_style`, biometrics & bio-rules |
| Athlete Playbook | `brain/coach/playbook.md` | Living personal coaching dossier: motivation, lifestyle constraints, gut tolerance, indoor/sensor setup & empirical dose-response rules |
| Daily Readiness | `brain/coach/readiness.md` | Morning check-in & wearable wellness log (`RHR`, `HRV RMSSD`, sleep, soreness, `leg_pain`, `GRÜN / GELB-A / GELB-B / ROT`) separated from logistical `[blocked]` dates |
| Macro Plan | `brain/coach/macro-plan.md` | Season periodization table by ISO calendar week (`Base`, `Build`, `Peak`, `Taper`, `Deload`) with staleness tracking |
| Power & Pace Curves | `brain/coach/power-curve.md` | 5-Epoch matrix (`42d` · `90d` · `180d` · `365d` · `All-Time`) with Peak-Provenance badges (`✓ max` / `~ submax`), Capability Envelope, durability tiers & running splits |
| Activity & Feedback Log | `brain/coach/activities.md` | Training history with `W'bal`, torque/cadence, CHO oxidation, steady `Pw:Hr`, intraday HR fusion, and preserved athlete feedback |
| Workout Library | `brain/coach/workouts/` | Deterministically compiled `.zwo` and binary ANT+ `.fit` workouts (with cadence targets) for Hammerhead Karoo, Garmin, and smart trainers |

## Architecture (`atlas.py coach` + `atlas_lib/{coach_engine,pillars_engine,health_engine,coach_connectors,fit_writer}.py`)

1. **Adaptive Depth (`simple | standard | pro`):**
   - `simple`: calm, jargon-free guidance respecting `brain/calendar/` blockers with zero metric nagging.
   - `standard`: training zones, 14-day calendar workouts, macro phases, Strava sync, and `.zwo`/`.fit` workouts.
   - `pro`: full 0-token 7-Pillar sports-science engine (`pillars_engine.py`) — physiological power-spike filter (`SPIKE_FILTER_VERSION = 2`), Chorley bi-exponential 1-Hz `W'bal` ODE (with individual `tau_w_mult`), inverse Mader `vLamax_met` & `FatMax`, Townsend 2-segment altitude hypoxia, Mateo-March intensity-weighted durability, Minetti/Morin running bridge, RED-S guard, and Lower/Upper strength `e1RM` interference tracking.
2. **Hybrid Multi-Horizon Capability Engine (`v1.9.0`):**
   - Separates three non-circular quantities: **Peak Potential** (`365d`/`All-Time` ceiling), **Deterministic Prior** (continuous 3-pool daily detraining ODE + confounder-gated Submax-EF & LSCT + intraday HR fusion + Bayesian update + physical `W'` floor), and **Active Working Anchor** (`working_cp_w` with TTL, set explicitly via `atlas.py coach set-profile --working-cp ...`). Passive winter/base riding never overwrites the working anchor downward.
3. **100 % Chat-First & Optional Connectors (`brain/_secrets/`):**
   - Zero local HTML dashboards — all telemetry, timelines (`coach inspect`), comparisons (`coach compare`), and 1-Hz workout simulations (`coach simulate --solve`) render directly in chat.
   - Pure-stdlib connectors for **Strava** (BYO credentials or external broker, `--backfill-peaks`), **Google Health API v4** (`biometrics.json` + 30-day rolling intraday HR/sleep/steps cache), **Hammerhead Karoo** (`.zwo` calendar push), **Garmin Connect** (`.fit` workout push & wellness pull), and **Intervals.icu** — plus background sync via `atlas.py pulse --job coach-sync`.
