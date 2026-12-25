from __future__ import annotations

import ast
import os
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "target",
    "vendor",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "coverage",
    ".idea",
    ".vscode",
    "eggs",
}

SECRET_FILENAME_RE = re.compile(
    r"(?:^\.env(?:\..+)?$|^secrets\..*|\.(?:pem|key|p12|pfx|jks|kdbx)$|^id_(?:rsa|ed25519|ecdsa))",
    re.IGNORECASE,
)

SOURCE_EXTENSIONS: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".sql": "sql",
    ".html": "html",
    ".css": "css",
}

CONFIG_FILENAMES = {
    "pyproject.toml",
    "package.json",
    "cargo.toml",
    "go.mod",
    "dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "makefile",
}

GITHUB_REPO_RE = re.compile(
    r"^(?:https?://github\.com/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)

JS_IMPORT_RE = re.compile(
    r"""(?:import\s+[\s\S]*?\s+from\s+|import\s+|require\s*\(\s*)['"]([^'"]+)['"]"""
)
JS_FUNC_RE = re.compile(
    r"""(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_]\w*)|(?:export\s+)?class\s+([A-Za-z_]\w*)"""
)
GO_IMPORT_RE = re.compile(r'"([^"]+)"')
GO_FUNC_RE = re.compile(r"func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(")
RS_MOD_RE = re.compile(r"(?:use\s+crate::([A-Za-z0-9_:]+)|mod\s+([A-Za-z_]\w*)\s*;)")
RS_FUNC_RE = re.compile(r"(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_]\w*)")


def normalize_github_repo(raw: str) -> tuple[str, str]:
    """Return (slug 'owner/repo', https_clone_url) or raise ValueError."""
    text = (raw or "").strip()
    m = GITHUB_REPO_RE.match(text)
    if not m:
        raise ValueError("Enter a valid GitHub repo like 'owner/repo' or 'https://github.com/owner/repo'.")
    slug = m.group(1)
    owner, name = slug.split("/", 1)
    if not owner or not name or ".." in slug:
        raise ValueError("Invalid GitHub repository slug.")
    return slug, f"https://github.com/{slug}.git"


def _is_secret_file(filename: str) -> bool:
    if filename.lower() == ".env.example":
        return False
    return bool(SECRET_FILENAME_RE.match(filename))


def _infer_role(rel_path: str, routes: list[str], functions: list[str]) -> str:
    low = rel_path.lower()
    parts = low.split("/")
    stem = Path(low).stem
    if "test" in parts or "tests" in parts or stem.startswith("test_") or stem.endswith("_test") or ".test." in low or ".spec." in low:
        return "test"
    if stem in {"main", "app", "cli", "wsgi", "asgi", "server", "index"} and len(parts) <= 3:
        return "entrypoint"
    if routes or any(k in low for k in ("route", "api", "endpoint", "controller", "handler", "view")):
        return "api"
    if any(k in low for k in ("db", "store", "model", "schema", "repo", "migration", "sql", "database")):
        return "data"
    if any(k in low for k in ("template", "component", "page", "ui", "static", "style")) or low.endswith((".html", ".css", ".tsx", ".jsx")):
        return "ui"
    if any(k in low for k in ("config", "setting", "env", "constant")):
        return "config"
    return "core"


def _infer_cluster(rel_path: str) -> str:
    parts = Path(rel_path).parts
    if len(parts) == 1:
        return "root"
    if parts[0] in {"src", "lib", "pkg", "app", "packages"} and len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _parse_python(content: str) -> dict[str, Any]:
    imports: list[dict[str, Any]] = []
    classes: list[str] = []
    functions: list[str] = []
    routes: list[str] = []

    try:
        tree = ast.parse(content)
    except SyntaxError:
        return {"imports": [], "classes": [], "functions": [], "routes": []}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append({"module": alias.name, "level": 0, "names": []})
        elif isinstance(node, ast.ImportFrom):
            imports.append(
                {
                    "module": node.module or "",
                    "level": int(node.level or 0),
                    "names": [a.name for a in node.names],
                }
            )

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            classes.append(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("__"):
                functions.append(node.name)
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                    method = dec.func.attr.lower()
                    if method in {"get", "post", "put", "patch", "delete", "websocket", "route"}:
                        path_arg = ""
                        if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                            path_arg = dec.args[0].value
                        routes.append(f"{method.upper()} {path_arg or node.name}")

    return {
        "imports": imports,
        "classes": classes[:20],
        "functions": functions[:25],
        "routes": routes[:20],
    }


def _parse_js_ts(content: str) -> dict[str, Any]:
    imports = [{"module": m, "level": 0, "names": []} for m in JS_IMPORT_RE.findall(content)]
    classes: list[str] = []
    functions: list[str] = []
    for fn, cls in JS_FUNC_RE.findall(content):
        if fn:
            functions.append(fn)
        if cls:
            classes.append(cls)
    return {
        "imports": imports,
        "classes": classes[:20],
        "functions": functions[:25],
        "routes": [],
    }


def _parse_go_rs(content: str, lang: str) -> dict[str, Any]:
    if lang == "go":
        imports = [{"module": m, "level": 0, "names": []} for m in GO_IMPORT_RE.findall(content)]
        funcs = GO_FUNC_RE.findall(content)[:25]
        return {"imports": imports, "classes": [], "functions": funcs, "routes": []}
    imports = []
    for use_m, mod_m in RS_MOD_RE.findall(content):
        target = use_m or mod_m
        if target:
            imports.append({"module": target.replace("::", "/"), "level": 0, "names": []})
    syms = RS_FUNC_RE.findall(content)[:25]
    return {"imports": imports, "classes": [], "functions": syms, "routes": []}


def _detect_cycles(node_ids: list[str], adj: dict[str, list[str]], max_cycles: int = 8) -> list[list[str]]:
    visited: set[str] = set()
    in_stack: set[str] = set()
    stack: list[str] = []
    cycles: list[list[str]] = []
    seen_sigs: set[tuple[str, ...]] = set()

    def dfs(u: str) -> None:
        if len(cycles) >= max_cycles:
            return
        visited.add(u)
        in_stack.add(u)
        stack.append(u)
        for v in adj.get(u, []):
            if v in in_stack:
                idx = stack.index(v)
                cyc = stack[idx:] + [v]
                sig = tuple(sorted(set(cyc)))
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    cycles.append(cyc)
            elif v not in visited:
                dfs(v)
        stack.pop()
        in_stack.remove(u)

    for nid in node_ids:
        if nid not in visited:
            dfs(nid)
    return cycles


def _build_mermaid(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str:
    # Compact, readable Mermaid diagram focusing on top non-test modules
    primary = [n for n in nodes if n["role"] != "test"][:32]
    allowed = {n["id"] for n in primary}
    id_map = {n["id"]: f"N{i}" for i, n in enumerate(primary)}

    by_cluster: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for n in primary:
        by_cluster[n["cluster"]].append(n)

    lines = ["flowchart LR"]
    for cluster, items in sorted(by_cluster.items()):
        safe_c = re.sub(r"[^A-Za-z0-9_]", "_", cluster)
        lines.append(f'  subgraph {safe_c}["{cluster}"]')
        for n in items:
            label = n["label"].replace('"', "'")
            lines.append(f'    {id_map[n["id"]]}["{label}"]')
        lines.append("  end")

    for e in edges:
        if e["source"] in allowed and e["target"] in allowed:
            lines.append(f'  {id_map[e["source"]]} --> {id_map[e["target"]]}')

    return "\n".join(lines)


def analyze_directory(
    root_dir: Path,
    *,
    repo_name: str,
    repo_url: str = "",
    max_files: int = 400,
) -> dict[str, Any]:
    """Walk a repository directory and produce a structured dependency graph + metrics."""
    root = root_dir.resolve()
    source_files: list[Path] = []
    config_files: list[str] = []
    truncated = False

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            if _is_secret_file(fname):
                continue
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(root).as_posix()
            if fname.lower() in CONFIG_FILENAMES:
                config_files.append(rel)
            ext = fpath.suffix.lower()
            if ext in SOURCE_EXTENSIONS:
                if len(source_files) >= max_files:
                    truncated = True
                    continue
                source_files.append(fpath)

    # Index lookup maps for resolving internal imports
    py_module_to_rel: dict[str, str] = {}
    rel_set: set[str] = set()

    for fpath in source_files:
        rel = fpath.relative_to(root).as_posix()
        rel_set.add(rel)
        if fpath.suffix.lower() == ".py":
            parts = list(Path(rel).with_suffix("").parts)
            if parts and parts[-1] == "__init__":
                parts = parts[:-1]
            if not parts:
                continue
            dotted = ".".join(parts)
            py_module_to_rel[dotted] = rel
            # Also register without leading src/ prefix (standard Python src-layout)
            if parts[0] == "src" and len(parts) > 1:
                py_module_to_rel[".".join(parts[1:])] = rel

    nodes_raw: list[dict[str, Any]] = []
    raw_imports_by_rel: dict[str, list[dict[str, Any]]] = {}
    lang_counts: Counter[str] = Counter()
    total_loc = 0

    for fpath in source_files:
        rel = fpath.relative_to(root).as_posix()
        ext = fpath.suffix.lower()
        lang = SOURCE_EXTENSIONS[ext]
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        loc = sum(1 for ln in text.splitlines() if ln.strip())
        total_loc += loc
        lang_counts[lang] += 1

        if lang == "python":
            parsed = _parse_python(text)
        elif lang in {"javascript", "typescript"}:
            parsed = _parse_js_ts(text)
        elif lang in {"go", "rust"}:
            parsed = _parse_go_rs(text, lang)
        else:
            parsed = {"imports": [], "classes": [], "functions": [], "routes": []}

        raw_imports_by_rel[rel] = parsed["imports"]
        role = _infer_role(rel, parsed["routes"], parsed["functions"])
        cluster = _infer_cluster(rel)

        nodes_raw.append(
            {
                "id": rel,
                "label": Path(rel).name,
                "path": rel,
                "language": lang,
                "cluster": cluster,
                "role": role,
                "loc": loc,
                "classes": parsed["classes"],
                "functions": parsed["functions"],
                "routes": parsed["routes"],
                "fan_in": 0,
                "fan_out": 0,
            }
        )

    # Resolve internal edges
    edge_set: set[tuple[str, str]] = set()
    external_deps: Counter[str] = Counter()

    def resolve_py(src_rel: str, imp: dict[str, Any]) -> list[str]:
        level = imp["level"]
        mod = imp["module"]
        names = imp["names"]
        candidates: list[str] = []

        if level > 0:
            src_parts = list(Path(src_rel).parent.parts)
            # strip leading src if present when matching against src-stripped index
            base = src_parts[: max(0, len(src_parts) - (level - 1))]
            if mod:
                candidates.append(".".join(base + mod.split(".")))
            for nm in names:
                candidates.append(".".join(base + (mod.split(".") if mod else []) + [nm]))
        else:
            if mod:
                candidates.append(mod)
                for nm in names:
                    candidates.append(f"{mod}.{nm}")

        hits: list[str] = []
        for cand in candidates:
            cand_clean = cand.lstrip(".")
            if cand_clean in py_module_to_rel:
                hits.append(py_module_to_rel[cand_clean])
            elif cand_clean.startswith("src.") and cand_clean[4:] in py_module_to_rel:
                hits.append(py_module_to_rel[cand_clean[4:]])
        if not hits and level == 0 and mod:
            top = mod.split(".")[0]
            if top and top not in {"__future__", "os", "sys", "re", "json", "math", "time", "typing", "pathlib", "datetime", "collections", "functools", "itertools", "logging", "dataclasses", "asyncio", "contextlib", "unittest", "enum", "io", "csv", "hashlib", "hmac", "tempfile", "subprocess", "ast", "urllib", "random", "decimal", "sqlite3", "threading", "zoneinfo"}:
                external_deps[top] += 1
        return hits

    def resolve_js(src_rel: str, spec: str) -> str | None:
        if not spec.startswith("."):
            pkg = spec.split("/")[0] if not spec.startswith("@") else "/".join(spec.split("/")[:2])
            if pkg:
                external_deps[pkg] += 1
            return None
        base_dir = Path(src_rel).parent
        joined = Path(os.path.normpath((base_dir / spec).as_posix())).as_posix()
        for suffix in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", "/index.ts", "/index.tsx", "/index.js"):
            cand = joined + suffix
            if cand in rel_set:
                return cand
        return None

    for n in nodes_raw:
        src_rel = n["id"]
        lang = n["language"]
        for imp in raw_imports_by_rel.get(src_rel, []):
            if lang == "python":
                for tgt in resolve_py(src_rel, imp):
                    if tgt != src_rel:
                        edge_set.add((src_rel, tgt))
            elif lang in {"javascript", "typescript"}:
                tgt = resolve_js(src_rel, imp["module"])
                if tgt and tgt != src_rel:
                    edge_set.add((src_rel, tgt))
            elif lang == "rust":
                mod_path = imp["module"].split("/")[0]
                for cand_rel in rel_set:
                    if Path(cand_rel).stem == mod_path and cand_rel != src_rel:
                        edge_set.add((src_rel, cand_rel))
                        break

    edges = [{"source": s, "target": t} for s, t in sorted(edge_set)]
    adj: dict[str, list[str]] = defaultdict(list)
    node_map = {n["id"]: n for n in nodes_raw}
    for e in edges:
        adj[e["source"]].append(e["target"])
        node_map[e["source"]]["fan_out"] += 1
        node_map[e["target"]]["fan_in"] += 1

    cycles = _detect_cycles([n["id"] for n in nodes_raw], adj)
    hubs = sorted(nodes_raw, key=lambda x: (x["fan_in"], x["loc"]), reverse=True)[:5]
    clusters = sorted({n["cluster"] for n in nodes_raw})
    all_routes = [
        {"route": r, "file": n["path"]}
        for n in nodes_raw
        for r in n["routes"]
    ]

    metrics = {
        "file_count": len(nodes_raw),
        "edge_count": len(edges),
        "total_loc": total_loc,
        "languages": dict(lang_counts.most_common()),
        "cluster_count": len(clusters),
        "cycle_count": len(cycles),
        "route_count": len(all_routes),
        "truncated": truncated,
        "top_external_deps": [k for k, _ in external_deps.most_common(12)],
        "hubs": [{"id": h["id"], "label": h["label"], "fan_in": h["fan_in"], "loc": h["loc"]} for h in hubs],
    }

    return {
        "repo_name": repo_name,
        "repo_url": repo_url,
        "analyzed_at": datetime.now(UTC).isoformat(),
        "clusters": clusters,
        "config_files": sorted(config_files)[:20],
        "routes": all_routes[:40],
        "cycles": cycles,
        "metrics": metrics,
        "nodes": nodes_raw,
        "edges": edges,
        "mermaid": _build_mermaid(nodes_raw, edges),
    }


def clone_and_analyze_github(
    repo_input: str,
    *,
    max_files: int = 400,
    timeout_seconds: int = 45,
) -> dict[str, Any]:
    """Shallow-clone a public GitHub repo into a temp directory and analyze it."""
    slug, clone_url = normalize_github_repo(repo_input)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"

    with tempfile.TemporaryDirectory(prefix="carto_") as tmpdir:
        dest = Path(tmpdir) / "repo"
        cmd = [
            "git",
            "clone",
            "--depth",
            "1",
            "--single-branch",
            "--no-tags",
            clone_url,
            str(dest),
        ]
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Cloning {slug} timed out after {timeout_seconds}s.") from exc

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "git clone failed").strip().splitlines()[-1]
            raise RuntimeError(f"Could not clone {slug}: {err}")

        return analyze_directory(
            dest,
            repo_name=slug,
            repo_url=f"https://github.com/{slug}",
            max_files=max_files,
        )


def build_demo_repo_map() -> dict[str, Any]:
    """Create a realistic synthetic FastAPI + Worker + Frontend repo in a temp dir and analyze it."""
    files = {
        "pyproject.toml": '[project]\nname = "acme-commerce"\n',
        "Dockerfile": "FROM python:3.12-slim\n",
        "src/acme/config.py": (
            "from pydantic_settings import BaseSettings\n\n"
            "class Settings(BaseSettings):\n"
            "    database_url: str = 'sqlite:///acme.db'\n"
            "    redis_url: str = 'redis://localhost:6379'\n"
        ),
        "src/acme/db/models.py": (
            "from dataclasses import dataclass\n\n"
            "@dataclass\nclass Order:\n    id: str\n    total_eur: float\n\n"
            "@dataclass\nclass Customer:\n    id: str\n    email: str\n"
        ),
        "src/acme/db/repository.py": (
            "from acme.config import Settings\n"
            "from acme.db.models import Order, Customer\n\n"
            "class OrderRepository:\n"
            "    def get_order(self, order_id: str) -> Order | None: return None\n"
            "    def save_order(self, order: Order) -> None: pass\n"
        ),
        "src/acme/services/pricing.py": (
            "from acme.db.models import Order\n\n"
            "def apply_discount(order: Order, pct: float) -> float:\n"
            "    return round(order.total_eur * (1 - pct), 2)\n"
        ),
        "src/acme/services/checkout.py": (
            "from acme.db.repository import OrderRepository\n"
            "from acme.services.pricing import apply_discount\n"
            "from acme.workers.events import publish_order_event\n\n"
            "def complete_checkout(repo: OrderRepository, order_id: str) -> dict:\n"
            "    order = repo.get_order(order_id)\n"
            "    publish_order_event(order_id)\n"
            "    return {'status': 'paid', 'total': apply_discount(order, 0.1) if order else 0}\n"
        ),
        "src/acme/workers/events.py": (
            "from acme.config import Settings\n\n"
            "def publish_order_event(order_id: str) -> None:\n"
            "    pass\n"
        ),
        "src/acme/workers/emailer.py": (
            "from acme.workers.events import publish_order_event\n"
            "from acme.db.repository import OrderRepository\n\n"
            "def send_receipt(order_id: str) -> None:\n"
            "    pass\n"
        ),
        "src/acme/api/orders.py": (
            "from fastapi import APIRouter\n"
            "from acme.db.repository import OrderRepository\n"
            "from acme.services.checkout import complete_checkout\n\n"
            "router = APIRouter()\n\n"
            "@router.get('/api/orders')\n"
            "def list_orders(): return []\n\n"
            "@router.post('/api/orders/checkout')\n"
            "def checkout(order_id: str): return complete_checkout(OrderRepository(), order_id)\n"
        ),
        "src/acme/api/health.py": (
            "from fastapi import APIRouter\n"
            "from acme.config import Settings\n\n"
            "router = APIRouter()\n\n"
            "@router.get('/api/health')\n"
            "def health(): return {'ok': True}\n"
        ),
        "src/acme/main.py": (
            "from fastapi import FastAPI\n"
            "from acme.config import Settings\n"
            "from acme.api import orders, health\n\n"
            "app = FastAPI()\n"
            "def create_app(): return app\n"
        ),
        "web/src/api.ts": (
            "export async function fetchOrders() { return fetch('/api/orders'); }\n"
            "export async function submitCheckout(id: string) { return fetch('/api/orders/checkout'); }\n"
        ),
        "web/src/components/Cart.tsx": (
            "import { submitCheckout } from '../api';\n"
            "export function Cart() { return null; }\n"
        ),
        "web/src/App.tsx": (
            "import { fetchOrders } from './api';\n"
            "import { Cart } from './components/Cart';\n"
            "export function App() { return Cart(); }\n"
        ),
        "tests/test_checkout.py": (
            "from acme.services.checkout import complete_checkout\n"
            "from acme.db.repository import OrderRepository\n\n"
            "def test_checkout(): assert complete_checkout(OrderRepository(), '1')['status'] == 'paid'\n"
        ),
    }

    with tempfile.TemporaryDirectory(prefix="carto_demo_") as tmpdir:
        root = Path(tmpdir)
        for rel, content in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        return analyze_directory(
            root,
            repo_name="demo/acme-commerce",
            repo_url="",
            max_files=400,
        )
