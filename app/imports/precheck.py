"""Fast pre-check (trusted, reads the repository as data, a few seconds): reject a repository that can't
run on Cognex's workers before any build, discovery, generated example or wrapper is attempted.

Rejected, each with a one-line reason quoting the repository:
  gpu        the README says a CUDA/NVIDIA GPU is required, or the dependencies are CUDA builds
             (torch+cu121, download.pytorch.org/whl/cu*, cupy-cuda*, pycuda, flash-attn...). Not
             nvidia-*-cu12: PyPI's ordinary torch for Linux pulls those in, and it runs on CPU.
  conda      only a conda/pixi environment describes the dependencies (no pip packaging or requirements)
  docker     only a Dockerfile/compose file describes how to run it
  model      every model the repository downloads is larger than MODEL_LIMIT_MB (smallest variant counts)
  package    no pip-installable Python package: no packaging, no requirements, nothing importable
Unknown is never a rejection: a size that can't be read in time, or a host that doesn't answer, passes.
"""
from __future__ import annotations

import concurrent.futures
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.imports import repodocs, weights

MODEL_LIMIT_MB = 100
NETWORK_SECONDS = 4.0        # all size lookups together; the whole check stays under 5 s
REQ_FILES = ("requirements.txt", "requirements-cpu.txt", "requirements/base.txt", "pyproject.toml", "setup.py",
             "setup.cfg", "environment.yml", "environment.yaml")
CUDA_DEP = re.compile(
    r"(?im)^[^#\n]*?(?:"
    r"\b(?:torch|torchvision|torchaudio)\b[^\n]*\+cu\d{2,3}"       # torch==2.1.0+cu121
    r"|download\.pytorch\.org/whl/cu\d{2,3}"                        # --index-url .../whl/cu121
    r"|\bcupy-cuda\w*"
    r"|\bpycuda\b"
    r"|\bflash[-_]attn\b"
    r"|\btensorrt\b"
    r"|\bspconv-cu\d+"
    r")")


def _read(p: Path, limit: int = 400_000) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")[:limit] if p.is_file() else ""
    except OSError:
        return ""


def _line(text: str, m: re.Match) -> str:
    start = text.rfind("\n", 0, m.start()) + 1
    end = text.find("\n", m.end())
    return " ".join(text[start:end if end >= 0 else None].split())[:160]


def _hf_size(model: str, timeout: float) -> Optional[int]:
    """Bytes of the weights a model id downloads (one format: safetensors if it has them), or None."""
    url = f"https://huggingface.co/api/models/{urllib.parse.quote(model, safe='/')}?blobs=true"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=weights.UA), timeout=timeout) as r:  # noqa: S310
            files = [(s.get("rfilename") or "", int(s.get("size") or 0)) for s in json.loads(r.read()).get("siblings") or []]
    except (urllib.error.URLError, OSError, ValueError, TypeError):
        return None
    files = [(n, b) for n, b in files if n.rsplit(".", 1)[-1] in weights.WEIGHT_EXT and not weights.HF_SKIP.search(n)]
    if not files:
        return None
    safe = [b for n, b in files if n.endswith(".safetensors")]
    return sum(safe) if safe else sum(b for _, b in files)


def _url_size(url: str, timeout: float) -> Optional[int]:
    try:
        req = urllib.request.Request(url, headers=weights.UA, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - known model hosts only
            return int(r.headers.get("X-Linked-Size") or r.headers.get("Content-Length") or 0) or None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _models_too_large(repo: Path, deadline: float) -> Optional[str]:
    """A reason when every model the repository downloads is over the limit (unknown sizes pass)."""
    found = weights.find(repo)
    refs = [("hf", h) for h in found["hf"]] + [("url", u) for u in found["urls"]]
    if not refs:
        return None
    sizes: Dict[str, Optional[int]] = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    try:
        jobs = {pool.submit(_hf_size if kind == "hf" else _url_size, ref, NETWORK_SECONDS): ref for kind, ref in refs}
        try:
            for fut in concurrent.futures.as_completed(jobs, timeout=max(0.1, deadline - time.monotonic())):
                sizes[jobs[fut]] = fut.result()
        except concurrent.futures.TimeoutError:
            pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    known = [s for s in (sizes.get(ref) for _, ref in refs) if s]
    if len(known) < len(refs) or not known:
        return None                       # a model of unknown size might be small: not a rejection
    smallest = min(known)
    if smallest <= MODEL_LIMIT_MB * 1024 * 1024:
        return None
    name = min(((ref, sizes[ref]) for _, ref in refs), key=lambda x: x[1])[0]
    shown = Path(urllib.parse.urlparse(name).path).name if name.startswith("http") else name
    return (f"needs a model download of {smallest // (1024 * 1024)} MB ({shown}, its smallest model); "
            f"the limit is {MODEL_LIMIT_MB} MB")


def check(src: Path, plan: Dict[str, Any], readme: Optional[str]) -> Optional[Dict[str, str]]:
    """{"requirement", "reason"} when the repository can't run on the workers, else None."""
    deadline = time.monotonic() + NETWORK_SECONDS
    base = src / plan["root"] if plan.get("root") else src
    # GPU: the repository says so, or its dependencies are CUDA builds
    for req in repodocs.requirements(src, readme):
        if req["requirement"] == "gpu":
            return {"requirement": "gpu", "reason": f"needs an NVIDIA GPU: “{req['evidence'][:160]}”"}
    for name in REQ_FILES:
        for folder in dict.fromkeys([base, src]):
            text = _read(folder / name)
            m = CUDA_DEP.search(text) if text else None
            if m:
                return {"requirement": "gpu", "reason": f"needs an NVIDIA GPU: {name} requires a CUDA build "
                                                        f"(“{_line(text, m)}”)"}
    # environments Cognex can't build: conda-only or Docker-only
    pip_files = [n for n in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt") if (base / n).is_file()]
    py = plan.get("python") or {}
    if plan.get("pypi_project"):
        pass                                  # its own Python package on PyPI replaces the conda/Docker/C++ setup
    elif plan.get("runtime") in ("conda",) or (plan.get("conda") and not pip_files and plan.get("runtime") != "node"):
        return {"requirement": "conda", "reason": f"needs a conda/pixi environment ({', '.join(plan.get('conda') or ['conda'])}); "
                                                  f"Cognex installs pip packages only"}
    if plan.get("runtime") == "container":
        return {"requirement": "docker", "reason": f"only runs in Docker ({', '.join(plan.get('docker') or ['Dockerfile'])}); "
                                                   f"Cognex has no container runtime"}
    # a pip-installable Python package
    if plan.get("runtime") == "python" and not py.get("build") and not pip_files and not plan.get("root_detected") \
            and not plan.get("pypi_project"):
        importable = any(base.glob("*/__init__.py")) or any(p for p in base.glob("*.py") if p.stem not in ("setup",))
        if not importable:
            return {"requirement": "package", "reason": "has no pip-installable Python package (no pyproject.toml, "
                                                        "setup.py, requirements.txt or importable module)"}
    # model weights over the limit
    why = _models_too_large(src, deadline)
    if why:
        return {"requirement": "model", "reason": why}
    return None
