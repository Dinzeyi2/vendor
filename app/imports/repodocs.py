"""Reading a repository's documentation as text (trusted: nothing in the repo runs here).

- examples():      runnable examples outside the README (examples/, docs/, demos/, notebooks) for
                   discovery to try when the README has none
- requirements():  requirements Cognex can't meet on its workers, stated by the repo itself (a GPU,
                   folders of input/output files, API keys or accounts at run time), each with the
                   sentence or command that says so
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

DOC_DIRS = ("examples", "example", "docs", "doc", "demos", "demo", "tutorials", "tutorial", "notebooks", "samples",
            "sample", "quickstart", "getting_started")
SKIP_DIRS = {".git", "node_modules", "_build", "build", "site", "__pycache__", "_static", "_templates", "api",
             "reference", "changelog", "dev", "development", "contributing", "benchmarks", "tests", "test"}
FIRST = re.compile(r"(?i)quick|start|basic|usage|example|tutorial|intro|overview|getting|readme|index|demo|simple")
MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL = 25, 200_000, 1_500_000


def _cells(nb_text: str) -> List[str]:
    try:
        nb = json.loads(nb_text)
    except json.JSONDecodeError:
        return []
    out = []
    for cell in nb.get("cells") or []:
        if cell.get("cell_type") == "code":
            src = cell.get("source")
            out.append("".join(src) if isinstance(src, list) else str(src or ""))
    return out


def examples(root: Optional[Path]) -> List[Dict[str, Any]]:
    """Example files, the likeliest first (quickstart/basic/usage names, shallow paths, small files)."""
    if not root or not root.is_dir():
        return []
    found = []
    for d in DOC_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            rel = p.relative_to(root)
            if not p.is_file() or set(part.lower() for part in rel.parts[:-1]) & SKIP_DIRS:
                continue
            if p.suffix.lower() not in (".md", ".rst", ".py", ".ipynb") or p.name.startswith(("_", ".")):
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if 0 < size <= MAX_FILE_BYTES * (10 if p.suffix == ".ipynb" else 1):
                found.append((not FIRST.search(p.stem), len(rel.parts), size, str(rel).replace("\\", "/"), p))
        if len(found) > 500:
            break
    out, total = [], 0
    for _, _, _, rel, p in sorted(found)[:MAX_FILES]:
        text = p.read_text(encoding="utf-8", errors="replace")
        if p.suffix.lower() == ".ipynb":
            cells = _cells(text)
            total += sum(len(c) for c in cells)
            out.append({"source": rel, "kind": "notebook", "cells": cells[:60]})
        else:
            total += len(text)
            out.append({"source": rel, "kind": "script" if p.suffix.lower() == ".py" else "page", "text": text})
        if total > MAX_TOTAL:
            break
    return out


GPU_REQUIRED = re.compile(
    r"(?i)[^.\n]*\b(?:nvidia|cuda|gpus?)\b[^.\n]{0,160}\b(?:is|are) (?:required|necessary|needed|mandatory)\b[^.\n]*"
    r"|[^.\n]*\b(?:requires?|needs?|must have)\b[^.\n]{0,40}\b(?:an? )?(?:nvidia |cuda[- ]capable |cuda )?gpus?\b[^.\n]*"
    r"|[^.\n]*\bcuda\b[^.\n]{0,60}\b(?:toolkit )?(?:is )?(?:required|needed)\b[^.\n]*")
GPU_OPTIONAL = re.compile(r"(?i)optional|if available|recommended|faster|speed ?up|cpu[- ]only works|"
                          r"also (?:runs|works) on cpu|works (?:for|on) (?:all )?cpu|\bcpu,|this feature|"
                          r"\boption\b|accelerat|instead of|\bno (?:cuda|gpus?|nvidia)\b|"
                          r"\bnot (?:required|needed|necessary)\b|without (?:an? )?(?:gpu|cuda|nvidia)|"
                          r"\bis(?:n't| not)\b|\bare(?:n't| not)\b")
SHELL = re.compile(r"```(?:sh|bash|shell|console|zsh)?[^\n]*\n(.*?)```", re.S)
IN_FLAGS = r"(?:-i|--input|--inputs|--input[-_]dir|--input[-_]path|--img[-_]path|--img[-_]dir|--image[-_]dir|--source|-s|--src)"
OUT_FLAGS = r"(?:-o|--output|--outdir|--out[-_]dir|--output[-_]dir|--output[-_]path|--save[-_]dir|--results?[-_]dir)"
FOLDERISH = r"(?:[\w./<>~-]*(?:dir|folder|images|imgs|frames|inputs|outputs|results|/)>?|[\w./~-]*/path/to/[\w./-]*)"
API_KEY = re.compile(r"(?:export|setx?)\s+([A-Z][A-Z0-9_]*(?:API_KEY|_TOKEN|_SECRET|ACCESS_KEY))\b|"
                     r"os\.environ\[[\"']([A-Z][A-Z0-9_]*(?:API_KEY|_TOKEN|_SECRET))[\"']\]")


def requirements(root: Optional[Path], readme: Optional[str]) -> List[Dict[str, str]]:
    """Unsupported requirements the repository states, each with its own words as evidence."""
    text = readme or ""
    out: List[Dict[str, str]] = []
    for m in GPU_REQUIRED.finditer(text):
        sentence = " ".join(m.group(0).split())
        if not GPU_OPTIONAL.search(sentence):
            out.append({"requirement": "gpu", "evidence": sentence[:240],
                        "why": "needs an NVIDIA GPU (CUDA); Cognex's workers run on CPU only"})
            break
    for block in SHELL.findall(text):
        for line in block.splitlines():
            cmd = line.strip().lstrip("$ ").strip()
            if re.search(rf"(?:^|\s){IN_FLAGS}\s+{FOLDERISH}(?:\s|$)", cmd) and \
                    re.search(rf"(?:^|\s){OUT_FLAGS}\s+{FOLDERISH}(?:\s|$)", cmd):
                out.append({"requirement": "folders", "evidence": cmd[:240],
                            "why": "reads a folder of input files and writes a folder of results; a Cognex "
                                   "operation takes and returns individual files and values"})
                break
        if any(o["requirement"] == "folders" for o in out):
            break
    keys = sorted({k for m in API_KEY.finditer(text) for k in m.groups() if k})
    if keys:
        out.append({"requirement": "credentials", "evidence": ", ".join(keys[:4]),
                    "why": "needs an API key or account at run time; calls run without network access or "
                           "secrets"})
    return out
