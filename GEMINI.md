# repo-cartographer — Project Memory & Conventions

## Architecture
- **Stack:** Python 3.12, FastAPI, `uv`, SQLite (WAL mode for persisted repo maps & Q&A), Cytoscape.js + Dagre + Tailwind split-pane UI.
- **Static Analyzer (`src/repo_cartographer/analyzer.py`):** Shallow-clones public GitHub repos into temp dirs (strictly skipping `.env`, `secrets.enc.*`, keys, binaries, and vendor dirs), parses Python AST + JS/TS/Go/Rust imports, extracts symbols & HTTP routes, resolves internal module edges, detects circular dependencies & hub modules, and generates Mermaid diagrams.
- **Narrator (`src/repo_cartographer/narrator.py`):** OpenAI-compatible `AsyncOpenAI` client (Hetzner Inference API) that turns compact repo graph summaries into architectural overviews, subsystem guides, hotspots, and grounded Q&A (automatic deterministic fallback when LLM credentials are unset).
- **Deployment:** Single Docker container bound to `127.0.0.1:8004:8000` (`docker-compose.yml`), non-root user, `mem_limit: 512m`, persistent Docker volume (`cartographer_data:/app/data`), optional `/unlock` passcode gate (`SITE_PASSCODE`).

## Security & Secrets
- Never read, edit, or commit `.env`, `secrets.enc.env`, or `.sops.yaml`. Never read `.env` or secret files inside analyzed repositories. Keep `.env.example` up to date whenever new environment variables are introduced.
