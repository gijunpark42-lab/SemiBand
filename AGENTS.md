# SemiBand (Trading) — instructions for any coding agent (Codex, Claude, …)

Read in this order before doing anything: `HANDOFF.md` (current state + baton protocol) → `README.md` (how the system
works, commands) → `RESEARCH.md` "Evaluation protocol" and the last three sections (what was tried, what is open).

## Hard rules

- **Paper trading only.** `config.PAPER = True`; there is no live-account switch. Output is research, not advice.
- **Never write into the earnings-ai project** (`..\earnings-ai`: `chains/`, `graph/`, `company_metrics.json`, `investing/`).
  Trading only reads its graph. Do not "improve" it, do not run its pipelines.
- **Never overwrite `state/backtest.sqlite`** (the live learner's warm start). Backtests write `state/backtest<tag>.sqlite`;
  always pass `--tag`. `state/ledger.sqlite` is the live ledger: read it, never edit it by hand.
- **Never touch `.claude/worktrees/backtest-live`** (registered, locked, active) or other `.claude/worktrees/*`.
- **Do not disturb the live cycle.** Task Scheduler runs `SemiBand-Cycle` weekdays 03:30 PT (orders 09:30 ET) and
  `SemiBand-Guardian` hourly 07:35–13:05 PT. Do not run `cycle.py` without `--dry-run` outside those, do not kill them,
  do not change `config.py` live defaults while a cycle is running (they are imported at start, but the next run picks them up).
- **Claude calls.** Live agents use Claude through the user's Max subscription via a local server (`agents/llm.py`).
  If you are not Claude Code, you cannot use it: run everything with `--no-llm` / `--dry-run --no-llm`. Backtests never
  call any LLM. Any research script that calls Claude must use `config.LLM_MODEL_RESEARCH`, never the live model.
- **Evaluation protocol is not optional** (RESEARCH.md): 500 days, `--exec open`, daily refits, OOS split 2025-09-24,
  one knob at a time, adopt only when OOS Sharpe improves and full-window Sharpe/score do not fall, and beyond the noise
  band (±20% return / ±0.15 Sharpe). Never re-sweep the 220-day in-sample window alone. Log every trial in RESEARCH.md.
- **Git.** Work on a branch (`git switch -c codex/<topic>`), commit your own work with clear messages, never push to
  `main`, never force-push, never merge to main — the user merges. Do not commit `state/` outputs (they are gitignored).
- **Surgical changes.** Touch only what the task needs; match existing style; no speculative abstractions or features.
- **Handing back.** Append a dated entry to the "Session log" at the bottom of `HANDOFF.md` before you stop (see the
  protocol there). That entry is what the next agent reads first.

## Environment

- Python: `C:\Users\calif\AppData\Local\Python\bin\python.exe`, always with `PYTHONUTF8=1`.
- Windows 11, PowerShell 5.1 (no `&&`). Git Bash is available.
- `web/` is a Next.js app on Vercel (project `semiband`); it has its own `web/AGENTS.md`. All code and UI text are English.
