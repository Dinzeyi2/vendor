"""Model weights: download what a repo's code loads at run time, at build time, so calls (which run
offline) find it. Trusted code: the repo is read as text, nothing in it runs.

What is found (README + source files):
  - Hugging Face model ids passed to from_pretrained / snapshot_download / hf_hub_download / pipeline
    -> the Hugging Face cache layout (HF_HOME), used offline (HF_HUB_OFFLINE=1)
  - direct links to weight files (.pth .pt .ckpt .safetensors .bin .onnx ...) on model hosts
    (huggingface.co/.../resolve/..., GitHub releases, PyTorch / Meta / Google storage, Zenodo)
    -> torch.hub's cache (TORCH_HOME/hub/checkpoints/<file>) and the folder the code reads them
       from (e.g. checkpoints/<file>, as referenced in the source; else checkpoints/)
Downloads are HTTPS only, from those hosts only, within the worker profile's weights budget
(smallest files first when a repo lists several variants), and checked against the free disk.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.imports import profiles

UA = {"User-Agent": "Cognex-Importer/1.0"}
WEIGHT_EXT = ("pth", "pt", "ckpt", "safetensors", "bin", "onnx", "h5", "keras", "pb", "tflite", "gguf", "npz",
              "pkl", "pickle", "joblib", "model", "params", "caffemodel", "weights", "tar")
HOSTS = ("huggingface.co", "hf.co", "github.com", "objects.githubusercontent.com", "download.pytorch.org",
         "dl.fbaipublicfiles.com", "storage.googleapis.com", "zenodo.org", "openaipublic.azureedge.net",
         "openaipublic.blob.core.windows.net", "pjreddie.com", "s3.amazonaws.com")
TEXT_SUFFIXES = {".py", ".md", ".rst", ".txt", ".yaml", ".yml", ".json", ".cfg", ".toml", ".sh", ".ipynb"}
SKIP_DIRS = {".git", "node_modules", "site", "wheels", "buildenv", "tests", "test", "docs"}
HF_ID = r"[A-Za-z0-9][\w.-]{0,95}/[A-Za-z0-9][\w.-]{0,95}"
HF_CALL = re.compile(r"(?:from_pretrained|snapshot_download|hf_hub_download|pipeline|load_model|create_model)\s*\(\s*"
                     r"(?:[^)]{0,200}?\b(?:repo_id|model|pretrained_model_name_or_path|model_id)\s*=\s*)?"
                     r"[\"'](?:hf[-_]hub:)?(" + HF_ID + r")[\"']")
HF_ASSIGN = re.compile(r"\b(?:repo_id|model_id|model_name|hf_repo|checkpoint)\s*[:=]\s*[\"'](?:hf[-_]hub:)?(" + HF_ID + r")[\"']")
URL = re.compile(r"https://[^\s\"'<>()\[\]`]+?\.(?:" + "|".join(WEIGHT_EXT) + r")(?:\?download=true)?(?=[\s\"'<>()\[\]`,]|$)")
HF_SKIP = re.compile(r"(?i)(^|/)(onnx|openvino|coreml|tflite|flax_model|tf_model|rust_model|.*\.msgpack$|.*\.h5$|"
                     r"\.gitattributes$|.*\.(png|jpe?g|gif|mp4|webp)$)")


def _texts(repo: Path, limit: int = 3000):
    n = 0
    for p in repo.rglob("*"):
        if n >= limit:
            return
        if p.suffix.lower() in TEXT_SUFFIXES and p.is_file() and not (set(p.relative_to(repo).parts[:-1]) & SKIP_DIRS):
            try:
                if p.stat().st_size <= 1_000_000:
                    n += 1
                    yield p, p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue


def find(repo: Path) -> Dict[str, Any]:
    """{"hf": [model ids], "urls": [weight URLs], "dirs": {file name: folder it is read from}}"""
    hf, urls, texts = [], [], []
    for path, text in _texts(repo):
        if path.suffix == ".py":
            texts.append(text)          # where files are opened from: the code, not the docs
        for m in HF_CALL.finditer(text):
            hf.append(m.group(1))
        if path.suffix == ".py":
            for m in HF_ASSIGN.finditer(text):
                hf.append(m.group(1))
        for m in URL.finditer(text):
            urls.append(m.group(0))
    hf = [h for h in dict.fromkeys(hf) if not h.startswith((".", "/")) and ".." not in h and not h.endswith(tuple("." + e for e in WEIGHT_EXT))]
    urls = [u for u in dict.fromkeys(urls) if (urllib.parse.urlparse(u).hostname or "").endswith(HOSTS)]
    code = "\n".join(texts)
    dirs = {}
    for u in urls:
        name = Path(urllib.parse.urlparse(u).path).name
        stem = re.escape(name.split(".")[0][:12])
        m = re.search(r"[\"']([\w./-]*?/)?" + stem, code)   # 'checkpoints/depth_anything_v2_{encoder}.pth'
        d = (m.group(1) or "") if m else ""
        dirs[name] = d.strip("./") or "checkpoints"
    return {"hf": hf[:8], "urls": urls[:40], "dirs": dirs}


def _get(url: str, timeout: int = 60):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)  # noqa: S310 (allowlisted https)


def _size(url: str) -> Optional[int]:
    try:
        req = urllib.request.Request(url, headers=UA, method="HEAD")
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
            return int(r.headers.get("Content-Length") or 0) or None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _download(url: str, dest: Path, limit: int) -> int:
    host = urllib.parse.urlparse(url).hostname or ""
    if not url.startswith("https://") or not host.endswith(HOSTS):
        raise ValueError("not an allowed model host")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    total = 0
    with _get(url, timeout=120) as r, open(tmp, "wb") as fh:
        final = urllib.parse.urlparse(r.geturl()).hostname or ""
        if not r.geturl().startswith("https://") or not (final.endswith(HOSTS) or final.endswith(".hf.co")
                                                         or final.endswith("cloudfront.net") or final.endswith("amazonaws.com")
                                                         or final.endswith("githubusercontent.com")):
            raise ValueError("redirected off the model hosts")
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError("larger than the weights budget")
            fh.write(chunk)
    tmp.replace(dest)
    return total


def _hf_snapshot(model: str, hf_home: Path, budget: int) -> Tuple[int, Optional[str]]:
    try:
        with _get(f"https://huggingface.co/api/models/{model}?blobs=true", timeout=30) as r:
            info = json.loads(r.read(5 * 1024 * 1024))
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        return 0, f"{model}: not found on Hugging Face ({type(exc).__name__})"
    sha = info.get("sha")
    files = [(s["rfilename"], int(s.get("size") or 0)) for s in info.get("siblings") or [] if not HF_SKIP.search(s["rfilename"])]
    names = {f for f, _ in files}
    if any(f.endswith(".safetensors") for f in names):  # the same weights in several formats: keep safetensors
        files = [(f, s) for f, s in files if not re.search(r"\.(bin|pt|pth|ckpt)$", f)]
    total = sum(s for _, s in files)
    if not sha or not files:
        return 0, f"{model}: no files"
    if total > budget:
        return 0, f"{model}: {total // profiles.MB} MB is over the weights budget ({budget // profiles.MB} MB)"
    base = hf_home / "hub" / f"models--{model.replace('/', '--')}"
    snap = base / "snapshots" / sha
    got = 0
    for f, _ in files:
        if ".." in Path(f).parts:
            continue
        got += _download(f"https://huggingface.co/{model}/resolve/{sha}/{urllib.parse.quote(f)}", snap / f, budget - got)
    (base / "refs").mkdir(parents=True, exist_ok=True)
    (base / "refs" / "main").write_text(sha)
    return got, None


def fetch(repo: Path, out: Path, profile: str = "standard") -> Dict[str, Any]:
    """Download the repo's weights into out/weights; returns the environment and notes for calls."""
    found = find(repo)
    weights = out / "weights"
    env = {"HF_HOME": str(weights / "hf"), "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
           "HF_DATASETS_OFFLINE": "1", "TORCH_HOME": str(weights / "torch"), "HF_HUB_DISABLE_TELEMETRY": "1"}
    if not found["hf"] and not found["urls"]:
        return {"env": env, "downloaded": [], "skipped": []}
    budget = profiles.get(profile)["weights_mb"] * profiles.MB
    profiles.require_disk(out, budget // profiles.MB, "Downloading the model weights")
    used, downloaded, skipped = 0, [], []
    for model in found["hf"]:
        try:
            n, why = _hf_snapshot(model, weights / "hf", budget - used)
        except (ValueError, urllib.error.URLError, OSError) as exc:
            n, why = 0, f"{model}: {exc}"
        used += n
        (downloaded.append(f"hf:{model} ({n // profiles.MB} MB)") if n else skipped.append(why))
    sized = sorted(((u, _size(u) or 0) for u in found["urls"]), key=lambda x: x[1] or 1 << 62)
    for url, size in sized:                    # smallest first: one working variant beats none
        name = Path(urllib.parse.urlparse(url).path).name
        if size and used + size > budget:
            skipped.append(f"{name}: {size // profiles.MB} MB is over the remaining weights budget")
            continue
        target = weights / "torch" / "hub" / "checkpoints" / name
        try:
            n = _download(url, target, budget - used)
        except (ValueError, urllib.error.URLError, OSError) as exc:
            skipped.append(f"{name}: {exc}"[:200])
            continue
        used += n
        local = repo / found["dirs"].get(name, "checkpoints") / name   # where the code opens it
        try:
            local.parent.mkdir(parents=True, exist_ok=True)
            if not local.exists():
                try:
                    os.link(target, local)          # same file, no second copy on disk
                except OSError:
                    shutil.copyfile(target, local)
        except OSError:
            pass
        downloaded.append(f"{name} ({n // profiles.MB} MB)")
    got = {Path(urllib.parse.urlparse(u).path).name for u, _ in sized
           if (weights / "torch" / "hub" / "checkpoints" / Path(urllib.parse.urlparse(u).path).name).is_file()}
    sizes = {Path(urllib.parse.urlparse(u).path).name: size for u, size in sized}
    variants = variant_map(sizes, got)
    if variants:
        env["COGNEX_WEIGHT_VARIANTS"] = json.dumps(variants)
    return {"env": env, "downloaded": downloaded, "skipped": skipped[:20], "variants": variants}


def variant_map(sizes: Dict[str, int], downloaded: set) -> Dict[str, str]:
    """Model-size variants: weight files whose names differ only by one token (…_vits.pth, …_vitb.pth,
    …_vitl.pth). Every variant token, downloaded or not, maps to the smallest variant that was
    downloaded, so an example that names a large (or skipped) variant runs with one that fits."""
    groups: Dict[str, list] = {}
    for name, size in sizes.items():
        parts = re.split(r"([_.-])", name)
        for i, tok in enumerate(parts):
            if tok and tok not in "_.-" and not tok.isdigit():
                groups.setdefault("".join(parts[:i]) + "|" + "".join(parts[i + 1:]), []).append((size, tok, name))
    out: Dict[str, str] = {}
    for members in groups.values():
        have = [(size, tok) for size, tok, name in members if name in downloaded]
        if len(members) < 2 or not have:
            continue
        small_size, small = min(have)
        for size, tok, name in members:
            if tok != small and (name not in downloaded or size > small_size):
                out.setdefault(tok, small)
    return out
