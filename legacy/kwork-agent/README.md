# AI Freelance Agency

**Status: Work in progress / prototype.** A Python prototype for taking a freelance brief through assessment, an offer draft, fulfillment and quality review. The repository includes the original [project assistant](README.ru.md), an earlier independent MVP that imports listings and prepares drafts for manual submission.

## What the prototype does

- Runs synthetic marketplace scenarios through the same Python orchestration and persistence used by the application. Case 16 models a revision after delivery.
- Routes supported spreadsheet and analytics tasks to Python executors. SQLite tracks projects, offers, orders, task dependencies, outputs and execution events.
- Provides a Telegram operator interface and an experimental Kwork browser adapter. The portfolio demo runs locally with a simulated buyer and marketplace.

## Architecture and roles

```mermaid
flowchart LR
  Brief[Synthetic brief] --> Market[Sandbox marketplace]
  Market <--> Orchestrator[Python orchestrator]
  Orchestrator <--> State[(SQLite)]
  Orchestrator --> Router[Task routing and DAG]
  Router --> Python[Deterministic executors]
  Router -. optional model calls .-> Codex[Codex CLI]
  Router -. generated transformations .-> WASI[Wasmtime runtime]
  Python --> QA[Acceptance checks]
  WASI --> QA
  QA --> Market
  Telegram[Telegram operator interface] -. optional .-> Orchestrator
```

The orchestrator resolves dependencies, queues ready tasks and records outcomes. A failed dependency blocks downstream work. Quality checks compare artifacts with input data and acceptance criteria. The simulated buyer can request changes and accept a revised artifact. The platform adapter records uncertain submissions for reconciliation.

Scout and Data include deterministic program logic. The optional model-backed paths use Codex for assessment, drafting, planning, specialist work and semantic review. Role names in the registry describe responsibilities. The default demo uses deterministic execution and simulated participants. Optional WASI execution runs generated transformations in a constrained guest.

## Repository layout

- `agency-prototype/agency/` contains the orchestration, adapters, SQLite state layer and sandbox.
- `agency-prototype/skills/` contains role instructions used by the optional model paths.
- `agency-prototype/tests/` contains prototype tests and synthetic fixtures.
- `kwork_agent/` contains the earlier project assistant.

## Local demo

Use Python 3.14 on Windows. From the repository root in PowerShell:

```powershell
cd agency-prototype
py -3.14 -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -r requirements.txt
& $python -m agency.sandbox list
& $python -m agency.sandbox run 16 --id portfolio-demo
& $python -m agency.sandbox status 16 --id portfolio-demo
```

The commands use synthetic data and store artifacts in `agency-prototype/state/sandbox/portfolio-demo/`. The demo requires no credentials. Run the original assistant separately using its own instructions.

## Verification

To run the prototype suite, install `requirements-dev.txt` inside `agency-prototype` and run `python -m pytest -q` there. For this portfolio update, scenario 16 reached `accepted` on revision 2 with zero model calls. The run used Python 3.14 and an existing dependency environment. Automated test suites were skipped.

## Limitations and roadmap

The workflow is demonstrated with synthetic briefs. Live marketplace access, external submissions, Telegram delivery and model-backed execution are outside this release verification. Browser and Telegram behavior depends on external interfaces. Further work includes making demo setup more reproducible, improving traceability of routing and QA decisions, and extending coverage for revisions and failed dependencies.
