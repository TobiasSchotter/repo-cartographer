# repo-cartographer

Interactive codebase architecture maps powered by static AST/import dependency analysis, Cytoscape.js graph visualization, and OpenAI-compatible LLM architectural synthesis.

## Features
- **GitHub & Demo Repo Mapping:** Shallow-clones any public GitHub repository (`owner/repo` or URL) or loads the built-in multi-service demo codebase.
- **Static Cartography (0 LLM tokens):** Extracts Python AST imports, classes, functions, FastAPI/Flask routes, JS/TS/Go/Rust imports, fan-in/fan-out hub scores, circular dependencies, and Mermaid diagrams.
- **LLM Architecture Brief & Q&A:** Synthesizes high-level system overview, subsystem breakdown, request flow, and architectural hotspots via Hetzner Inference API (with graceful fallback when unset).
- **Interactive Graph UI:** Cytoscape.js split-pane canvas with Hierarchy / Force / Concentric layouts, node inspector, dependency highlighting, search/cluster filters, PNG export, and Mermaid copy.

## Quick Start
```bash
uv sync
uv run uvicorn repo_cartographer.main:app --reload --port 8004
```
