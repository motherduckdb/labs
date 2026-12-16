# MotherDuck Labs

Experimental projects, prototypes, and explorations from the MotherDuck team.

> **Heads up:** Everything in this repo is experimental. Code here is not production-supported, may change without notice, and is published primarily for inspiration, reference, and community tinkering.

## Projects

Each experiment lives in its own directory under [`projects/`](./projects/). Browse the list below or dive into a folder for project-specific READMEs.

<!-- BEGIN PROJECT LIST -->
| Project | What it is |
|---|---|
| [`agentic-malloy`](./projects/agentic-malloy/) | Experiment: is a Malloy semantic layer a better LLM substrate than markdown + SQL context on DABStep? Concluded — hypothesis not supported (91.2% vs the 99.8% baseline at ~2.5× prompt tokens); full findings in its `RESULTS.md` and a data-backed MotherDuck Dive. |
| [`agentic-sql-claude-edition`](./projects/agentic-sql-claude-edition/) | Single-setup agentic-SQL system for the DABStep benchmark — a compact skill plus a `fetch_context` semantic layer that discloses domain knowledge progressively. Hits 419/419 on the cleaned test set. |
| [`agentic-sql-context-mcp`](./projects/agentic-sql-context-mcp/) | Fork of `agentic-sql-claude-edition` with the hand-built local tools swapped for the MotherDuck context MCP — domain knowledge lives as MotherDuck guides fetched progressively, and data access runs over the same MCP server. 417/419 on the cleaned test set. |
| [`agentic-sql-mini`](./projects/agentic-sql-mini/) | Minimal A/B harness for the catalog-context-for-agents experiment — can descriptive column names alone replace prose docs as an agent's information source? |
| [`agentic-trace-context-mcp`](./projects/agentic-trace-context-mcp/) | Braintrust's MCP cost-per-task trace benchmark (20 questions over 4,000 τ²-bench support traces) run on MotherDuck through the context MCP, comparing column comments alone against MotherDuck guides. Guides help weaker models most: Haiku 5.5 went from 48/60 to 57/60. |
| [`bird-bench`](./projects/bird-bench/) | Text-to-SQL evaluation framework using the BIRD Mini-Dev benchmark with MotherDuck as the execution backend. |
| [`connections-eval-mini`](./projects/connections-eval-mini/) | Evaluate AI models on NYT Connections puzzles. Built for the Seattle Startup Summit evals workshop. |
| [`controllog`](./projects/controllog/) | Controllable logging library for AI/agentic systems — events + balanced postings, JSONL transport, optional MotherDuck upload. Shared dep of `agentic-sql-claude-edition`, `agentic-sql-mini`, `bird-bench`, and `connections-eval-mini`. |
| [`controllog-viz`](./projects/controllog-viz/) | Static HTML views for `controllog` datasets (JSONL or MotherDuck via one DuckDB layer) — a per-run review with a chain-of-thought conversation explorer and a cross-run dashboard with a run × question progression/regression matrix. |
| [`data-chat-mini`](./projects/data-chat-mini/) | Minimal "chat with your data" Next.js app — read-only agentic SQL over the MotherDuck MCP, inline `mviz` charts, IndexedDB history, durable context in MotherDuck guides, and `controllog` telemetry. Runs a fleet on one read scaling token. |
| [`data-outpost-lakehouses`](./projects/data-outpost-lakehouses/) | Data Outpost workshop: connect Claude Code, Codex, Copilot, Cursor, Claude Desktop, the ChatGPT desktop app and OpenCode to a local DuckDB file through the DuckDB MCP server, built from MotherDuck's public Iceberg tables. Cross-platform setup with uv. |
| [`dbt-charts-dives`](./projects/dbt-charts-dives/) | Publishes every dbt Charts board in a dbt project as a live MotherDuck Dive during an ordinary `dbt build` — an `on-run-end` hook stages the boards, a Flight compiles them with dbt Charts, and the Dive runs the board's SQL in the viewer's browser. |
| [`editable-slides-dive`](./projects/editable-slides-dive/) | Claude Code skill for slide decks as MotherDuck Dives: present mode with build steps and speaker notes, a slides-style editor that saves back through a Flight, live SQL charts and tables, copyable code snippets and links. Includes the full skill, templates, checker and push tools. |
| [`metadata_generator`](./projects/metadata_generator/) | Generate rich metadata for MotherDuck databases — profile statistics, LLM-generated descriptions, and SQL `COMMENT` statements. Used as a dep by `bird-bench`. |
| [`motherduck-dive-viewer`](./projects/motherduck-dive-viewer/) | Generic BI-style Next.js app — sign in with MotherDuck (OAuth 2.1 + PKCE), browse/search your Dives, and view them rendered inline via a server-side query proxy so no MotherDuck token ever reaches the browser. |
| [`postgres-vs-motherduck`](./projects/postgres-vs-motherduck/) | Same query, same `pg` driver, two engines side by side — a Next.js page fires one heavy aggregate at managed Postgres and at MotherDuck at once and charts each as it answers, with server-measured latency. Includes a Python pipeline to load Postgres → MotherDuck. Deploys to Vercel. |
| [`quackbot`](./projects/quackbot/) | Slack bot port of `data-chat-mini`'s chat-with-your-data agent — read-only MotherDuck SQL over MCP in Slack threads, `mviz` charts as PNGs, native Slack tables, MotherDuck guides as the context layer, Postgres-backed conversation state, and `controllog` telemetry. |
| [`react-components`](./projects/react-components/) | Open-source React components extracted from MotherDuck's website and docs — embed a public Dive, embed a private Dive, and an in-browser MotherDuck SQL editor. |
| [`the-agentic-company`](./projects/the-agentic-company/) | Turn-based business simulation of a fictional consumer-products brand: seven LLM department heads and an adversarial "market" agent run the company day by day over a modular ERP in DuckDB, with balanced journals and a public causal trail. Also generates the 40-question Agentic Company DABStep benchmark used by `agentic-sql-context-mcp`. |
<!-- END PROJECT LIST -->

## Structure

```
labs/
├── README.md          # This file
├── LICENSE            # MIT
└── projects/
    └── <project>/     # Self-contained experiment with its own README
```

Each project directory is self-contained: own README, own dependencies, own runtime. There is no shared build system — projects can use whatever language or stack makes sense.

## Contributing

These are experiments — issues and discussions are welcome, but expect a slower cadence than production repos. If you want to add a new experiment:

1. Create a folder under `projects/<your-experiment>/`.
2. Include a `README.md` covering: what it does, why it exists, how to run it, and known limitations.
3. Open a PR.

## License

[MIT](./LICENSE) — see the LICENSE file for the full text. Individual projects may carry their own license; check the project directory.
