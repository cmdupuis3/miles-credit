# CREDIT Studio GUI

The browser front end of CREDIT Studio: watch, act on and set up CREDIT experiments on NCAR HPC. The design is in
[`DESIGN.md`](DESIGN.md); this file is for working on the code.

It's a prebuilt Preact single-page app. `npm run build` writes it into credit-mcp's package data
(`../credit-mcp/src/credit_mcp/faces/static/gui/`), and `credit-studio` serves it at `/` with a strict
Content-Security-Policy. Users never need Node; only people changing the GUI do.

## Quick start

You need Node 20 or newer, and credit-mcp's Python environment (`../credit-mcp/.venv`).

```bash
npm install
```

```bash
npm run build
```

```bash
npm run fake-studio
```

Open the link `fake-studio` prints. It runs the real studio app and service against a scripted fake HPC
([`dev/fake_studio.py`](dev/fake_studio.py)), so nothing touches a real host. The fake HPC (credit-mcp's
`core/fake.py`) answers with the real `credit.remote` verbs run in-process, so it needs the miles-credit checkout at
`../miles-credit` (or miles-credit installed in credit-mcp's venv):

- **casper** (connected) has five experiments, one of each kind of state: training live (epochs advance every
  40 s), queued, stopped at walltime, failed with CUDA OOM, and trained-then-rolled-out.
- **derecho** needs Connect: confirm the host key, then any password and any Duo answer. One more experiment
  appears once you're in.
- Claude has asked for two things on `hrrr_conus_unet`: a resume and a config edit. They wait in Approvals, and
  the tool calls that led to them are in Activity.
- Both hosts have GPU-hour budgets in their `remote.yaml` (50 per plan, 1000 a day), enforced by the real `submit`:
  approving the resume asks for typed GPU-hours.
- Configs are gen2-shaped, with an anchor and flow lists. The fake `check` (the real one needs torch) takes 2 s and flags, among other things,
  `trainer.num_epoch` too large for the walltime. To see a refused save, edit a config under `.fake-studio/` by hand
  while the GUI has unsaved edits to it.

Type `offline`, `online`, `link`, `show [note]` (Claude's `show_in_studio` on the live run), `guide` (a four-step
`guide_user` to the epochs setting and Save) or `quit` in the fake studio's terminal. `--offline` restarts it with the last
state and casper unreachable, to see the stale states.

## Working on it

| Command | What it does |
|---|---|
| `npm run dev` | Vite on http://127.0.0.1:5173, proxying `/api`, `/events` and `/login` to the fake studio (or `CREDIT_STUDIO_URL`). Log in through the proxy: take the fake studio's link and change the port to 5173. |
| `npm run build` | Type-check, then build into credit-mcp's `static/gui/`. The studio serves the new build on the next page load. |
| `npm test` | Unit tests (vitest) for the logic in `src/lib/`. |
| `npm run typecheck` | `tsc --noEmit`. |
| `npm run gen-types` | Regenerate `src/api/types.gen.ts` from credit-mcp's Pydantic models (`credit-mcp/scripts/gen_ts.py`). |
| `npm run check-types` | Fail if `types.gen.ts` is out of date with the models. |

`npm run dev` hasn't been tried end to end yet; the build served by the fake studio has.

## Layout

```
src/
  api/        types.gen.ts (generated), client.ts, events.ts (SSE)
  lib/        pure logic, unit-tested: experiments and stages, metrics columns, formatting, routing, budgets
  state/      signals: the run list, hosts, approvals, the app-wide stream; per-run feeds; config drafts
  components/ top bar, rail, Connect dialog, plan view, shared bits
  views/      All experiments, Experiment (Setup, Training, Testing, Inference, Files; the Launch dialog), Approvals,
              New experiment
  charts/     a uPlot wrapper themed from the CSS tokens
  styles/     base.css (the sketch's CSS, tokenized) and gui.css (what the GUI adds)
dev/          fake_studio.py
```

## Rules the code keeps (DESIGN §2, §6)

- **Text from HPC is text.** Logs, configs, tracebacks, file contents, error messages and approval summaries are
  rendered as JSX text. Never `dangerouslySetInnerHTML`, never `innerHTML`.
- **Nothing from other origins at runtime.** Fonts and libraries are bundled. The studio sends
  `default-src 'self'` with no inline scripts; the build sets `assetsInlineLimit: 0` (no `data:` fonts) and turns off
  the inline module-preload polyfill. Dynamic styles go through Preact's `style` prop (the CSSOM), which the CSP
  allows; don't write `style="..."` into markup strings.
- **Every action shows its CLI command**, with a copy button (`<Cli cmd=… />`).
- **Nothing spends or writes in one click.** Submit, Resume, Cancel and template copies go through a confirmation;
  plans come from HPC (`POST /api/plans`), never from the browser.
- **Freshness is visible.** Show `as_of`, and mark stale data with the hatched badge, not a colour change.
- **The page never sees the token.** It uses the session cookie the one-time `/login` link sets.

## What's built

Phase 0 and phase 1 of DESIGN §10, plus first cuts of phase 2 and 3 screens:

- **Phase 0:** the Vite + Preact project, tokens and self-hosted fonts, the typed client generated from the
  Pydantic models, the fake host (gap 8), and the studio serving the GUI with a CSP (gap 9, in credit-mcp's
  `http_app.py`).
- **Phase 1:**
  - **Top bar:** host chips with Connect, sync status, Show commands (the CLI beside every action; off by default),
    and the approvals badge (also in the tab title).
  - **Rail and All experiments:** runs grouped by `save_loc` in the browser (gap 1).
  - **Lifecycle tabs:** Setup · Training · Testing · Inference · Files, each with its stages' status, derived from
    the runs (gap 2). Each tab's tooltip says what its stages were judged from.
  - **Monitor (Training, and the picked rollout on Inference):** a banner when something needs you, three cards
    (epoch, validation loss with best, job with the chain as a segmented bar), the loss/rmse/lr chart (log y, best
    epoch, table view), the per-variable table with live values, and the live log with grep.
  - **Files and Approvals:** Approvals includes the typed GPU-hour confirmation for plans over the per-plan budget.
- **Started from phases 2 and 3:**
  - **Resume and Cancel** dialogs.
  - **Launch dialog** (from each stage and the header's Launch…): the plan comes from HPC on every change, with the
    budget line and a confirmed Submit.
  - **Config editing:** forms for the common keys, any section as YAML, the studio's diff before Save, a refused
    save when the file changed on HPC (with the edits re-applied to the new file), and the check 3 s after the last
    edit with findings under their fields. gen1 configs and run snapshots open read-only. The editor and its YAML
    parser load the first time Setup opens.
  - **Testing:** validation by variable at the best epoch, until `render` and `scores` exist.
  - **Inference:** rollouts with their progress (inits written) and checkpoint, and their forecasts.
  - **New experiment:** copy a template.
- **The bridge to Claude (DESIGN §5.10):** the GUI tells the studio what it shows and logs what only it knows
  (views, unsaved edits, log searches, copied commands), so Claude's `get_studio_context` can catch up. Claude's
  `show_in_studio` arrives as a banner, and Activity (top bar) shows what you and Claude did, with a line marking how
  far Claude has read. The code is `state/bridge.ts`, `state/report.ts`, `lib/bridge.ts`, `views/Activity.tsx` and
  `components/ShowBanner.tsx`.
- **Claude's guides:** `guide_user` sets a stack of things for you to click. The top one gets a pulsing halo
  (`components/GuideHalo.tsx`), and clicking it pops the stack (`state/guide.ts`). Elements Claude can point at carry
  `data-guide="…"`. Add a fixed target to `GUIDE_FIXED_TARGETS` in credit-mcp's `models.py` and mark its element;
  `src/lib/guide.test.ts` fails if one is missing.

**Not yet:** the six-step New experiment wizard, Testing's maps and scorecard, the MCP Apps dashboard built from the
Monitor components. API gaps found while building are listed in
DESIGN §9; rows 12–17 are closed.
