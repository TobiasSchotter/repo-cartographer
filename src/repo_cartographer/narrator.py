from __future__ import annotations

import json
import logging
import re
from typing import Any

from openai import APIError, AsyncOpenAI

from repo_cartographer.config import Settings

logger = logging.getLogger(__name__)

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)


def strip_think_tags(text: str) -> str:
    return THINK_TAG_RE.sub("", text or "").strip()


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    text = strip_think_tags(raw_text)
    if not text:
        return {}
    match = JSON_FENCE_RE.search(text)
    if match:
        text = match.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    return json.loads(text)


def summarize_graph_for_llm(graph: dict[str, Any]) -> str:
    m = graph["metrics"]
    lines = [
        f"Repository: {graph['repo_name']}",
        f"Files: {m['file_count']} | Internal Edges: {m['edge_count']} | LOC: {m['total_loc']}",
        f"Languages: {m['languages']}",
        f"Config/Infra files: {', '.join(graph.get('config_files', [])) or 'none'}",
        f"Top external deps: {', '.join(m.get('top_external_deps', [])) or 'none'}",
        f"Hub modules (most imported): {[(h['id'], h['fan_in']) for h in m.get('hubs', [])]}",
        f"Circular dependencies: {graph.get('cycles', [])[:4]}",
    ]
    if graph.get("routes"):
        route_lines = [f"  - {r['route']} ({r['file']})" for r in graph["routes"][:18]]
        lines.append("Detected API Routes:\n" + "\n".join(route_lines))

    # Top ~45 non-test modules by importance (fan_in + loc)
    important = sorted(
        graph["nodes"],
        key=lambda n: (n["role"] != "test", n["fan_in"] * 100 + n["loc"]),
        reverse=True,
    )[:45]
    mod_lines = []
    for n in important:
        syms = (n["classes"][:4] + n["functions"][:5])[:6]
        sym_str = f" symbols=[{', '.join(syms)}]" if syms else ""
        mod_lines.append(
            f"  - {n['path']} [{n['role']}, {n['loc']} LOC, in={n['fan_in']}, out={n['fan_out']}]{sym_str}"
        )
    lines.append("Key Modules:\n" + "\n".join(mod_lines))

    edge_lines = [f"  - {e['source']} -> {e['target']}" for e in graph["edges"][:70]]
    if edge_lines:
        lines.append("Internal Dependency Edges (sample):\n" + "\n".join(edge_lines))
    return "\n\n".join(lines)


def build_fallback_brief(graph: dict[str, Any]) -> dict[str, Any]:
    m = graph["metrics"]
    langs = ", ".join(f"{k} ({v})" for k, v in m.get("languages", {}).items()) or "source files"
    hubs = m.get("hubs", [])
    hub_names = ", ".join(h["label"] for h in hubs[:3]) or "core modules"
    clusters = graph.get("clusters", [])

    subsystems = []
    for c in clusters[:8]:
        c_nodes = [n for n in graph["nodes"] if n["cluster"] == c]
        roles = sorted({n["role"] for n in c_nodes})
        subsystems.append(
            {
                "name": c,
                "purpose": f"{len(c_nodes)} files ({', '.join(roles)}) totaling {sum(n['loc'] for n in c_nodes):,} LOC.",
            }
        )

    hotspots = []
    if graph.get("cycles"):
        hotspots.append(f"{len(graph['cycles'])} circular import cycle(s) detected.")
    for h in hubs[:3]:
        if h["fan_in"] > 0:
            hotspots.append(f"{h['id']} is a central dependency hub imported by {h['fan_in']} module(s).")
    if not hotspots:
        hotspots.append("Low internal coupling detected across the analyzed files.")

    return {
        "summary": (
            f"{graph['repo_name']} contains {m['file_count']} analyzed files ({m['total_loc']:,} LOC) "
            f"across {langs}, connected by {m['edge_count']} internal dependency edges."
        ),
        "architecture_style": "Modular Layered Codebase",
        "data_flow": f"Primary dependencies converge on {hub_names}. Click any node in the graph to trace incoming and outgoing links.",
        "subsystems": subsystems,
        "hotspots": hotspots,
        "llm_generated": False,
    }


class ArchitectureNarrator:
    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        self.settings = settings
        self._client = client

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._client = AsyncOpenAI(
                base_url=self.settings.llm_base_url,
                api_key=self.settings.llm_api_key,
                timeout=90.0,
            )
        return self._client

    @property
    def _has_llm(self) -> bool:
        return self.settings.llm_configured or self._client is not None

    async def generate_brief(self, graph: dict[str, Any]) -> tuple[dict[str, Any], str]:
        if not self._has_llm:
            return build_fallback_brief(graph), "static-only"

        context = summarize_graph_for_llm(graph)
        messages = [
            {
                "role": "system",
                "content": (
                    "You are Repo Cartographer, a principal software architect.\n"
                    "Given a static AST/dependency graph of a repository, write a crisp, factual architectural brief.\n"
                    "Return ONLY valid JSON matching:\n"
                    '{"summary": "2-3 concise sentences explaining what the repo does and how it is structured.", '
                    '"architecture_style": "e.g. Layered FastAPI + React SPA", '
                    '"data_flow": "1-2 sentences tracing the main request or data flow from entrypoint to storage.", '
                    '"subsystems": [{"name": "cluster/dir", "purpose": "1 concise sentence"}], '
                    '"hotspots": ["1-3 concise observations about central hubs, coupling, or cycles"]}'
                ),
            },
            {"role": "user", "content": context},
        ]

        try:
            client = self._get_client()
            kwargs: dict[str, Any] = {
                "model": self.settings.llm_model,
                "temperature": 0.2,
                "messages": messages,
            }
            try:
                resp = await client.chat.completions.create(
                    **kwargs,
                    response_format={"type": "json_object"},
                )
            except APIError:
                resp = await client.chat.completions.create(**kwargs)

            raw = (resp.choices[0].message.content or "").strip()
            parsed = extract_json_payload(raw)
            if not parsed.get("summary"):
                raise ValueError("Missing summary in LLM brief")
            parsed["llm_generated"] = True
            return parsed, self.settings.llm_model
        except (APIError, ValueError, KeyError, json.JSONDecodeError) as exc:
            logger.warning("LLM brief generation failed (%s); using static fallback", exc)
            return build_fallback_brief(graph), "static-fallback"

    async def answer_question(
        self,
        graph: dict[str, Any],
        question: str,
        *,
        focused_node_id: str | None = None,
    ) -> tuple[str, int]:
        if not self._has_llm:
            m = graph["metrics"]
            msg = (
                f"Static mode (LLM not configured): `{graph['repo_name']}` has {m['file_count']} files, "
                f"{m['edge_count']} dependency edges, and top hubs {[h['id'] for h in m.get('hubs', [])[:3]]}. "
                "Add Hetzner Inference credentials via SOPS for interactive architectural Q&A."
            )
            return msg, 0

        context = summarize_graph_for_llm(graph)
        focus_note = f"\nCurrently selected file in UI: {focused_node_id}" if focused_node_id else ""
        try:
            client = self._get_client()
            resp = await client.chat.completions.create(
                model=self.settings.llm_model,
                temperature=0.2,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are Repo Cartographer, a principal software architect. Answer the user's question "
                            "concisely and accurately using ONLY the repository graph context provided. Cite exact file paths."
                        ),
                    },
                    {"role": "user", "content": f"{context}{focus_note}\n\nQuestion: {question}"},
                ],
            )
            content = strip_think_tags(resp.choices[0].message.content or "")
            u = getattr(resp, "usage", None)
            toks = int(getattr(u, "total_tokens", 0) or 0) if u else 0
            return content or "No response generated.", toks
        except APIError as exc:
            logger.warning("LLM Q&A failed: %s", exc)
            return f"LLM request failed: {exc}", 0
