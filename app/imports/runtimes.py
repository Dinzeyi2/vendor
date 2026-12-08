"""Runtimes: how each kind of project is fetched, built, discovered and called. Trusted code that
drives untrusted work through the sandbox:

  fetch    package managers download the locked dependencies with install scripts disabled, so no
           repo code runs; network allowed, but as a random unprivileged uid with no secrets
  build    compilers, PEP 517 backends, npm scripts, CMake/Make: sandbox, no network
  discover find the operation and a real sample call: sandbox, no network
  call     production execution: sandbox, no network, per call

Builds are cached by build key (commit + plan + lockfile + toolchain), so repeated imports of the
same repo, by any customer, reuse them. A new repo is detection plus, when needed, a repo
configuration (app/imports/plan.py); code here changes only for a genuinely new runtime.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import mimetypes
import os
import platform
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.config import ROOT, node_bin, node_headers, npm_cli, tool
from app.imports import installer, packaging, profiles, repodocs, sandbox, sources, weights
from app.imports.github import ImportFailure
from app.imports import plan as plans
from app.imports.plan import NeedsConfig, NeedsRuntime

BUILD_TIMEOUT = int(os.environ.get("COGNEX_BUILD_TIMEOUT", "1500"))
FETCH_TIMEOUT = 600
DISCOVER_TIMEOUT = 240
JOBS = str(max(1, min(4, os.cpu_count() or 1)))
MAX_ASSETS, MAX_ASSET_BYTES = 500, 50 * 1024 * 1024
_locks: Dict[str, threading.Lock] = {}


# -- build cache --------------------------------------------------------------------------------------
def _toolchain() -> Dict[str, str]:
    return {"python": platform.python_version(), "platform": f"{sys.platform}-{platform.machine()}",
            "node": os.path.basename(os.path.dirname(os.path.dirname(node_bin()))) or node_bin()}


def build_key(plan: Dict[str, Any], commit: str, src: Path) -> str:
    """Same commit + same build-relevant plan + same lockfile + same toolchain = same build."""
    base = src / plan["root"] if plan.get("root") else src
    locks = {}
    for name in ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock",
                 "poetry.lock", "requirements.txt", "pdm.lock"):
        p = base / name
        if p.is_file():
            locks[name] = hashlib.sha256(p.read_bytes()).hexdigest()
    relevant = {k: plan.get(k) for k in ("runtime", "root", "package", "version", "extra_requirements", "build",
                                         "executables", "assets", "service")}
    relevant["service_config"] = (plan.get("config") or {}).get("service")
    raw = json.dumps({"commit": commit, "plan": relevant, "locks": locks, "toolchain": _toolchain(), "v": 2},
                     sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def builds_dir() -> Path:
    """Shared build cache (COGNEX_BUILDS_DIR, else <imports dir>/builds)."""
    if os.environ.get("COGNEX_BUILDS_DIR"):
        return Path(os.environ["COGNEX_BUILDS_DIR"])
    from app.imports.jobs import imports_dir
    return imports_dir() / "builds"


def ensure_build(key: str, make: Callable[[Path], Dict[str, Any]]) -> Tuple[Path, Dict[str, Any], bool]:
    """(build dir, build info, reused?) — builds once per key; later imports and calls reuse it."""
    final = builds_dir() / key
    lock = _locks.setdefault(key, threading.Lock())
    with lock:
        if (final / "build.json").is_file():
            return final, json.loads((final / "build.json").read_text()), True
        # Built in place (build.json, written last, marks it complete): compiled programs often embed
        # absolute paths (their data directory), so the folder must not move after the build.
        shutil.rmtree(final, ignore_errors=True)
        final.mkdir(parents=True)
        try:
            info = make(final)
            (final / "build.json").write_text(json.dumps(info))
        except BaseException:
            shutil.rmtree(final, ignore_errors=True)
            raise
    return final, info, False


# -- sandbox helpers ----------------------------------------------------------------------------------
def _scratch() -> Path:
    from app.imports.jobs import imports_dir
    return imports_dir() / "tmp"


def _steps(steps: List[dict], *, network: bool, writable: List[Path], paths: List[str] = (), timeout: int,
           env: Optional[dict] = None, what: str = "build", plan: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    prof = profiles.get((plan or {}).get("profile", "standard"))
    timeout = max(timeout, prof["build_timeout"]) if not network else timeout
    res = sandbox.run("exec", {"steps": steps, "env": env or {}, "timeout": timeout}, paths=list(paths),
                      timeout=timeout + 30, scratch_root=_scratch(), profile="fetch" if network else "build",
                      network=network, writable=writable,
                      memory_mb=None if network else prof["build_memory_mb"])
    if res.get("ok"):
        return res
    if res.get("code") in ("sandbox_unavailable", "timeout", "sandbox_crashed"):
        raise ImportFailure("build_failed" if res.get("code") != "sandbox_unavailable" else "sandbox_unavailable",
                            f"The {what} step {('timed out after ' + str(timeout) + 's') if res.get('code') == 'timeout' else 'failed'}"
                            f": {res.get('reason', '')}"[:900])
    raise _explain_build(res, what)


def _explain_build(res: Dict[str, Any], what: str) -> ImportFailure:
    log = res.get("log_tail") or ""
    cmd = " ".join(res.get("failed") or [])[:200]
    low = log.lower()
    tail = "\n".join(log.strip().splitlines()[-12:])[-1500:]
    if re.search(r"could not resolve host|temporary failure in name resolution|network is unreachable|"
                 r"getaddrinfo|eai_again|failed to connect|connection refused|enotfound|permission denied \(13\)"
                 r".*socket|operation not permitted.*connect", low) and what != "fetch":
        return NeedsConfig(f"The {what} step tried to download something (`{cmd}`); builds run without network "
                           f"access, so everything must come from the lockfile or vendored sources.",
                           [{"field": "build.commands", "why": "build steps that don't download (vendor the files, or "
                                                               "pin them as dependencies)"}],
                           {"build": {"commands": [["..."]]}}, log_tail=tail)
    for marker, need in (("cargo", "a Rust toolchain (cargo/rustc)"), ("rustc", "a Rust toolchain (cargo/rustc)"),
                         ("go: command not found", "a Go toolchain"), ("javac", "a Java JDK"),
                         ("gfortran", "a Fortran compiler"), ("nvcc", "the CUDA toolkit")):
        if marker in low and ("not found" in low or "no such file" in low or "could not find" in low):
            return NeedsRuntime("toolchain", f"Building this project needs {need}, which the build workers "
                                             f"don't have.", [{"field": "runtime", "why": need}], log_tail=tail)
    m = re.search(r"(?:fatal error: |error: )([\w/.+-]+\.h): no such file", low)
    if m:
        return NeedsConfig(f"The build needs the C/C++ header {m.group(1)} from a system library that isn't "
                           f"installed on the build workers.",
                           [{"field": "build", "why": f"a system package that provides {m.group(1)}, or build options "
                                                      f"that disable that feature (cmake_args / make_args)"}],
                           {"build": {"cmake_args": ["-DWITH_FEATURE=OFF"]}}, log_tail=tail)
    if "command not found" in low or res.get("exit_code") == 127:
        return NeedsRuntime("toolchain", f"The {what} step needs a program the build workers don't have "
                                         f"(`{cmd}`).", [{"field": "runtime", "why": cmd}], log_tail=tail)
    return ImportFailure("build_failed", f"The {what} step failed (`{cmd}`, exit code {res.get('exit_code')}). "
                                         f"Last output: {tail[-600:]}", log_tail=tail)


def _copy_src(src: Path, plan: Dict[str, Any], dest: Path) -> Path:
    base = src / plan["root"] if plan.get("root") else src
    shutil.copytree(base, dest, symlinks=False, ignore=shutil.ignore_patterns(".git"))
    return dest


def _readme(base: Path) -> Optional[str]:
    for p in sorted(base.iterdir()) if base.is_dir() else []:
        if p.is_file() and re.match(r"(?i)^readme(\.(md|rst|txt|markdown))?$", p.name) and p.stat().st_size < 1_000_000:
            return p.read_text(encoding="utf-8", errors="replace")
    return None


def _env_for(plan: Dict[str, Any]) -> Dict[str, str]:
    return {k: str(v) for k, v in ((plan.get("build") or {}).get("env") or {}).items()}


def _discovered(res: Dict[str, Any]) -> Dict[str, Any]:
    if res.get("ok"):
        return res
    code = str(res.get("code") or "internal_error")
    reason = str(res.get("reason") or res.get("error") or "discovery failed")
    details = {"candidates": res["candidates"][:10]} if isinstance(res.get("candidates"), list) else {}
    if isinstance(res.get("stderr_tail"), str) and res["stderr_tail"].strip():
        details["log_tail"] = res["stderr_tail"][-1500:]
    if isinstance(res.get("traceback"), str) and res["traceback"].strip():   # an unexpected crash: where it happened
        details["traceback"] = res["traceback"][-6000:]
    if _report_of(res):   # the generated examples and wrappers that were tried: their code and errors
        details["generated"] = res["generated"]
    if code == "needs_configuration":
        raise NeedsConfig(reason, [{"field": "operation", "why": "which function or command to call, its inputs and "
                                                                  "a sample input"}],
                          {"operation": {"kind": "function", "target": "exported_name",
                                         "positional": ["{text}"], "input_schema": {"type": "object", "properties": {
                                             "text": {"type": "string"}}, "required": ["text"]},
                                         "sample_inputs": {"text": "example"}}}, **details)
    raise ImportFailure(code, reason, **details)


# -- python -------------------------------------------------------------------------------------------
def _wheel_meta(whl: Path) -> Dict[str, Any]:
    import zipfile
    meta: Dict[str, Any] = {"requires": [], "modules": [], "scripts": {}, "name": None, "summary": ""}
    with zipfile.ZipFile(whl) as z:
        names = z.namelist()
        info = next((n for n in names if n.endswith(".dist-info/METADATA")), None)
        if info:
            text = z.read(info).decode("utf-8", "replace")
            head = text.split("\n\n", 1)[0]
            for line in head.splitlines():
                k, _, v = line.partition(": ")
                if k == "Requires-Dist":
                    meta["requires"].append(v.strip())
                elif k == "Name":
                    meta["name"] = v.strip()
                elif k == "Summary":
                    meta["summary"] = v.strip()
        eps = next((n for n in names if n.endswith(".dist-info/entry_points.txt")), None)
        if eps:
            section = None
            for line in z.read(eps).decode("utf-8", "replace").splitlines():
                line = line.strip()
                if line.startswith("["):
                    section = line.strip("[]")
                elif section == "console_scripts" and "=" in line:
                    k, _, v = line.partition("=")
                    meta["scripts"][k.strip()] = v.strip().split("[")[0].strip()
        tops = set()
        for n in names:
            first = n.split("/")[0]
            if first.endswith((".dist-info", ".data")) or first.startswith("_") or first in ("tests", "test"):
                continue
            if "/" in n and n.split("/")[0].isidentifier():
                tops.add(first)
            elif n.endswith(".py") and "/" not in n:
                tops.add(n[:-3])
        meta["modules"] = sorted(tops)
    return meta


def _deps(requires: List[str]) -> List[str]:
    out = []
    for r in requires:
        marker = r.split(";", 1)[1] if ";" in r else ""
        if "extra" in marker.replace(" ", ""):
            continue
        out.append(r)
    return out


def _norm_dist(name: Optional[str]) -> str:
    return re.sub(r"[-_.]+", "-", (name or "").lower())


def _dist_name(proj: Path, py: Dict[str, Any]) -> Optional[str]:
    """The project's distribution name, as declared (pyproject.toml, setup.cfg or setup.py; read as data)."""
    if py.get("name"):
        return py["name"]
    cfg = proj / "setup.cfg"
    if cfg.is_file():
        m = re.search(r"(?m)^\s*name\s*=\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*$", cfg.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(1)
    setup = proj / "setup.py"
    if setup.is_file():
        try:
            name = packaging._setup_py(setup.read_text(encoding="utf-8", errors="replace")).get("name")
        except Exception:  # noqa: BLE001 - unparseable setup.py
            name = None
        if isinstance(name, str):
            return name
    return None


def _python_source_tree(proj: Path, plan: Dict[str, Any], site: Path, pins: Optional[List[str]], extra: List[str],
                        failure: ImportFailure) -> Dict[str, Any]:
    """Use the package straight from the repository (no build), with its dependencies as wheels."""
    info = packaging.analyze(proj, plan.get("repo_name", ""))
    if pins:
        installer.reinstall(pins, site)
    new_pins = pins or installer.install(info.dependencies + list(plan["python"].get("requires") or []) + extra, site)
    return {"runtime": "python", "module": plan.get("package") or info.module, "paths": [str(info.root), str(site)],
            "readme": info.readme, "summary": info.description, "pins": pins or new_pins, "scripts": {},
            "package_source": "the repository's source tree (its build failed: " + failure.reason[:200] + ")"}


def _norm_name(name: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _pypi_info(name: str) -> Optional[Dict[str, Any]]:
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(f"https://pypi.org/pypi/{name}/json",
                                                           headers={"User-Agent": "Cognex-Importer/1.0"}),
                                    timeout=20) as resp:   # noqa: S310 (fixed https host)
            return json.loads(resp.read(20 * 1024 * 1024))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def own_pypi_project(full_name: str, names: List[str], local: Optional[List[str]] = None,
                     declared: Optional[List[str]] = None) -> Optional[str]:
    """The repository's own project on PyPI: a name tried in order that is this repository's release.
    It is when its PyPI links (homepage, source, download...) point at this very GitHub repository, or
    when the repository itself declares the name (`declared`: its README's pip install or PyPI link, its
    packaging) and the name is also one of its own (`local`: the repo name without separators, as ortools
    is google/or-tools, or the folder its Python package lives in). A look-alike package is never used."""
    want = f"github.com/{full_name}".lower()
    local_norm = {_norm_name(n) for n in local or [] if n}
    declared_norm = {_norm_name(n) for n in declared or [] if n}
    for name in dict.fromkeys(n for n in names if n and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", n)):
        data = _pypi_info(name)
        if data is None:
            continue
        info = data.get("info") or {}
        links = [info.get("home_page"), info.get("download_url"), *(info.get("project_urls") or {}).values()]
        for link in links:
            url = re.sub(r"^https?://(www\.)?", "", str(link or "").strip().lower()).rstrip("/")
            url = url.removesuffix(".git")
            if url == want or url.startswith(want + "/") or url.startswith(want + "#"):
                return str(info.get("name") or name)
        if _norm_name(name) in local_norm and _norm_name(name) in declared_norm:
            return str(info.get("name") or name)
    return None


PIP_INSTALL = re.compile(r"(?im)\bpip3?\s+install\s+(?:(?:-[-\w]+|--)\s+)*[\"']?"
                         r"([A-Za-z0-9][A-Za-z0-9._-]{0,99})(?=[\s\"'\[<>=!~;`]|$)")
PYPI_LINK = re.compile(r"(?i)(?:pypi\.org/project/|pypi\.python\.org/pypi/|img\.shields\.io/pypi/\w+/|"
                       r"badge\.fury\.io/py/|pepy\.tech/(?:project|badge)/)([A-Za-z0-9][A-Za-z0-9._-]{0,99})")
NOT_A_PROJECT = {"pip", "setuptools", "wheel", "upgrade", "user", "git", "requirements", "requirements.txt", "dev",
                 "editable", "e", "r", "u"}


def _read_text(p: Path, limit: int = 300_000) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")[:limit] if p.is_file() else ""
    except OSError:
        return ""


def declared_pypi_names(src: Path, readme: Optional[str]) -> List[str]:
    """Package names the repository itself gives, read as text: `pip install X` and PyPI links in its
    README and install docs, then the name in pyproject.toml / setup.cfg / setup.py (root or a Python folder)."""
    names: List[str] = []
    docs = [src / "docs" / n for n in ("index.md", "index.rst", "installation.md", "installation.rst", "install.md")]
    for text in [readme or ""] + [_read_text(d) for d in docs]:
        names += [m.group(1) for m in PIP_INSTALL.finditer(text)]
        names += [m.group(1) for m in PYPI_LINK.finditer(text)]
    for folder in [src] + [src / d for d in plans.PYTHON_SUBDIRS]:
        m = re.search(r"(?ms)^\[(?:project|tool\.poetry)\][^\[]*?^name\s*=\s*[\"']([^\"']+)[\"']",
                      _read_text(folder / "pyproject.toml"))
        if m:
            names.append(m.group(1))
        m = re.search(r"(?m)^\s*name\s*=\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*$", _read_text(folder / "setup.cfg"))
        if m:
            names.append(m.group(1))
        m = re.search(r"\bname\s*=\s*[\"']([A-Za-z0-9][A-Za-z0-9._-]*)[\"']", _read_text(folder / "setup.py"))
        if m:
            names.append(m.group(1))
    out: List[str] = []
    for n in names:
        n = re.sub(r"\.(svg|png|json)$", "", n.strip().rstrip(".,"))
        if n.lower() not in NOT_A_PROJECT and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", n) and n not in out:
            out.append(n)
    return out[:12]


def _local_package_names(src: Path, plan: Dict[str, Any]) -> List[str]:
    """The repository's own names: its name, and its top-level folders that hold Python code."""
    out = [plan.get("repo_name") or ""]
    for folder in [src] + [src / d for d in plans.PYTHON_SUBDIRS]:
        if not folder.is_dir():
            continue
        for d in folder.iterdir():
            if d.is_dir() and not d.name.startswith((".", "_")) and \
                    ((d / "__init__.py").is_file() or (d / "python").is_dir() or any(d.glob("*.py"))):
                out.append(d.name)
    return out


def _wheel_here(files: List[Dict[str, Any]]) -> Optional[str]:
    """The kind of wheel a worker can install among a release's files: "compiled" (Linux x86-64 for this
    Python version, or the stable ABI), "pure" (none-any), or None."""
    tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    kind = None
    for f in files or []:
        fn = str(f.get("filename") or "")
        if not fn.endswith(".whl") or f.get("yanked"):
            continue
        if "x86_64" in fn and "linux" in fn and (f"-{tag}-" in fn or "-abi3-" in fn):
            return "compiled"
        if fn.endswith("-none-any.whl"):
            kind = "pure"
    return kind


def _has_wheel_here(data: Dict[str, Any]) -> bool:
    """The newest release has a wheel a worker can install: pure Python, or Linux x86-64 for this
    Python version (or the stable ABI)."""
    return _wheel_here(data.get("urls") or []) is not None


def prebuilt_release(src: Path, plan: Dict[str, Any]) -> Optional[str]:
    """The project's own released wheel that python_build installs instead of building anything (so the
    source's git submodules are never needed): the project chosen instead of a C/C++ build, or a packaged
    project whose release (this version, else the newest, as installer.published_wheel picks it) has a
    compiled wheel for the workers. A pure-Python wheel doesn't count: the source is built first then."""
    if plan.get("pypi_project"):
        return str(plan["pypi_project"])
    py = plan.get("python") or {}
    if plan.get("runtime") != "python" or not py.get("build") or plan.get("root_detected"):
        return None
    dist = _dist_name(src / plan["root"] if plan.get("root") else src, py)
    if not dist or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", dist):
        return None
    data = _pypi_info(dist)
    if not data:
        return None
    version = str(plan.get("version") or plan.get("version_hint") or "").lstrip("vV")
    kind = _wheel_here((data.get("releases") or {}).get(version) or []) if version else None
    kind = kind or _wheel_here(data.get("urls") or [])
    return dist if kind == "compiled" else None


def released_python_project(src: Path, plan: Dict[str, Any], readme: Optional[str]) -> Optional[str]:
    """A repository Cognex would otherwise build from C/C++ (or can't build: conda, Docker) that publishes
    its own Python package with a wheel for the workers: that package's name, else None."""
    full = plan.get("repo_full_name") or ""
    if not full:
        return None
    repo = plan.get("repo_name") or ""
    declared = declared_pypi_names(src, readme)
    own = own_pypi_project(full, declared + [repo, _norm_name(repo)], local=_local_package_names(src, plan),
                           declared=declared)
    if not own:
        return None
    data = _pypi_info(own)
    return own if data and _has_wheel_here(data) else None


def _repo_names(plan: Dict[str, Any], dist: Optional[str]) -> List[str]:
    repo = plan.get("repo_name") or ""
    bare = re.sub(r"(?i)^(python|py)[-_]|[-_](python|py)$", "", repo)
    return [n for n in (dist, repo, bare) if n]


def _with_submodules(src: Path, plan: Dict[str, Any], commit: str, out: Path) -> Path:
    """Fetch the git submodules skipped at import time (a prebuilt wheel was expected) and copy the
    project again with them."""
    from app.imports import github
    owner, repo = str(plan["repo_full_name"]).split("/", 1)
    github.fetch_submodules(github.RepoRef(owner, repo, None), commit, src)
    plan["submodules_skipped"] = False
    shutil.rmtree(out / "src", ignore_errors=True)
    return _copy_src(src, plan, out / "src")


def python_build(src: Path, plan: Dict[str, Any], out: Path, commit: str, pins: Optional[List[str]]) -> Dict[str, Any]:
    py = plan["python"]
    proj = _copy_src(src, plan, out / "src")
    site = out / "site"
    site.mkdir()
    extra = list(plan.get("extra_requirements") or [])
    version = plan.get("version") or plan.get("version_hint") or "0.0.0"
    # a rebuild of an existing import takes a released wheel here only if the import did (rebuild_source)
    release_ok = not plan.get("rebuild_source") or str(plan["rebuild_source"]).startswith("released")
    if (plan.get("root_detected") or not py.get("build")) and plan.get("repo_full_name") and release_ok:
        # No packaging at the repository's root: its own release on PyPI first (spotify/voyager, a C++
        # library with Python bindings in python/), then the python/ folder, then the plain source tree.
        declared = declared_pypi_names(src, _readme(src))
        own = plan.get("pypi_project") or own_pypi_project(
            plan["repo_full_name"], _repo_names(plan, _dist_name(proj, py)) + declared,
            local=_local_package_names(src, plan), declared=declared)
        pinned = next((p.split("==", 1)[1] for p in pins or [] if "==" in p and own and
                       _norm_dist(p.split("==")[0]) == _norm_dist(own)), None)
        released = installer.published_wheel(own, pinned or version, out / "released") if own else None
        if released:
            return _python_wheel(proj, plan, site, pins, extra, released, "released wheel (PyPI)")
        if plan.get("pypi_project"):   # chosen instead of a C/C++ source build: never fall back to that build
            raise ImportFailure("unsupported_dependency", f"The repository's Python package {own} has no wheel "
                                "Cognex's workers can install (Linux x86-64); Cognex doesn't build C/C++ "
                                "projects from source when they publish a package.")
    if not py.get("build"):  # plain source tree: import from the folder, wheels for dependencies
        info = packaging.analyze(proj, plan.get("repo_name", ""))
        module = plan.get("package") or info.module
        if pins:
            installer.reinstall(pins, site)
        new_pins = pins or installer.install(info.dependencies + extra, site)
        return {"runtime": "python", "module": module, "paths": [str(info.root), str(site)],
                "readme": info.readme, "summary": info.description, "pins": pins or new_pins, "scripts": {}}
    buildenv, wheels = out / "buildenv", out / "wheels"
    buildenv.mkdir()
    wheels.mkdir()
    # The project's own released wheel: compiled projects (C/C++/Cython/Rust extensions, system libraries
    # such as PROJ or libspatialindex) ship working binaries on PyPI that a build worker can't reproduce.
    dist = _dist_name(proj, py)
    pinned = next((p.split("==", 1)[1] for p in pins or [] if "==" in p and _norm_dist(p.split("==")[0]) == _norm_dist(dist)),
                  None)
    released = installer.published_wheel(dist, pinned or version, out / "released") if dist else None
    source = "pypi" if released and not released.name.endswith("-none-any.whl") else "source"
    if source == "source" and plan.get("submodules_skipped"):   # a build after all: it needs them
        proj = _with_submodules(src, plan, commit, out)
    if source == "source":
        try:
            installer.install(list(py.get("build_requires") or []), buildenv)  # wheels only; skips what's installed
            env = {"PYTHONPATH": str(buildenv), "PATH": sources.build_path(buildenv), "PYTHONNOUSERSITE": "1",
                   "PIP_NO_INDEX": "1", "PIP_NO_CACHE_DIR": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                   "PIP_NO_INPUT": "1", "SETUPTOOLS_SCM_PRETEND_VERSION": version, "PDM_BUILD_SCM_VERSION": version,
                   "VERSIONINGIT_VERSION": version, "MAKEFLAGS": f"-j{JOBS}", **_env_for(plan)}
            steps = [{"argv": [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--no-index",
                               "--wheel-dir", str(wheels), str(proj)], "cwd": str(proj)}]
            steps += [{"argv": c, "cwd": str(proj)} for c in (plan.get("build") or {}).get("commands", [])]
            _steps(steps, network=False, writable=[proj, wheels, buildenv], paths=[str(buildenv)],
                   timeout=BUILD_TIMEOUT, env=env, plan=plan)
            if not list(wheels.glob("*.whl")):
                raise ImportFailure("build_failed", "The build finished but produced no wheel.")
        except ImportFailure as failure:
            if released:            # a pure-Python release of the same project
                source = "pypi"
            else:                   # last resort: import straight from the source tree
                try:
                    return _python_source_tree(proj, plan, site, pins, extra, failure)
                except ImportFailure:
                    raise failure from None
    if source == "pypi":
        for old in wheels.glob("*.whl"):
            old.unlink()
        shutil.copyfile(released, wheels / released.name)
    built = sorted(wheels.glob("*.whl"))
    if not built:
        raise ImportFailure("build_failed", "The build finished but produced no wheel.")
    return _python_wheel(proj, plan, site, pins, extra, built[0],
                         "released wheel (PyPI)" if source == "pypi" else "built from the repository")


def _python_wheel(proj: Path, plan: Dict[str, Any], site: Path, pins: Optional[List[str]], extra: List[str],
                  wheel: Path, package_source: str) -> Dict[str, Any]:
    """Install one wheel (built here or the project's release) with its dependencies."""
    py = plan["python"]
    source = "pypi" if package_source.startswith("released") else "source"
    built = [wheel]
    meta = _wheel_meta(built[0])
    if pins:
        installer.reinstall(pins, site)
        new_pins = pins
    else:
        new_pins = installer.install(_deps(meta["requires"]) + extra, site)
        if source == "pypi" and meta.get("name"):   # rebuilds fetch the very same release
            new_pins = sorted(set(new_pins) | {f"{meta['name']}=={built[0].name.split('-')[1]}"})
    installer.install_wheel(built[0], site)
    wanted = plan.get("package")
    mods = meta["modules"]
    norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())  # noqa: E731
    keys = {norm(meta.get("name")), norm(plan.get("repo_name")), norm(py.get("name"))}
    module = wanted or next((m for m in mods if norm(m) in keys), None) or (mods[0] if len(mods) == 1 else None)
    return {"runtime": "python", "module": module, "modules": mods, "paths": [str(site)], "wheel": built[0].name,
            "package_source": package_source,
            "readme": _readme(proj), "summary": meta.get("summary") or "", "pins": new_pins,
            "scripts": meta["scripts"] or py.get("scripts") or {}}


def python_bins(build: Dict[str, Any]) -> Dict[str, List[str]]:
    out = {}
    for name, target in (build.get("scripts") or {}).items():
        mod, _, attr = target.partition(":")
        if not re.fullmatch(r"[A-Za-z_][\w.]*", mod) or not re.fullmatch(r"[A-Za-z_][\w.]*", attr or "main"):
            continue
        shim = (f"import sys; sys.argv[0] = {name!r}; from {mod} import {attr.split('.')[0]} as _f; "
                + (f"_f = _f.{'.'.join(attr.split('.')[1:])}; " if "." in attr else "") + "sys.exit(_f())")
        out[name] = [sys.executable, "-c", shim]
    return out


# -- node / frontend ----------------------------------------------------------------------------------
def _node_cmd(manager: str) -> List[str]:
    node = node_bin()
    if manager == "npm":
        cli = npm_cli()
        if not cli:
            raise NeedsRuntime("node", "npm isn't installed on the build workers.", [{"field": "runtime", "why": "npm"}])
        return [node, cli]
    corepack = Path(npm_cli() or "").parent.parent.parent / "corepack" / "dist" / "corepack.js"
    if manager in ("yarn", "pnpm") and corepack.is_file():
        return [node, str(corepack), manager]
    raise NeedsRuntime("node", f"This project uses {manager}, which isn't available on the build workers.",
                       [{"field": "runtime", "why": f"{manager} (or a package-lock.json so npm can be used)"}])


def node_build(src: Path, plan: Dict[str, Any], out: Path) -> Dict[str, Any]:
    nd = plan["node"]
    proj = _copy_src(src, plan, out / "src")
    cache = out / ".cache"
    cache.mkdir()
    env = {"npm_config_cache": str(cache), "npm_config_update_notifier": "false", "npm_config_fund": "false",
           "npm_config_audit": "false", "COREPACK_HOME": str(cache / "corepack"), "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
           "CI": "1", "NODE_ENV": "development", **_env_for(plan)}
    if node_headers():
        env["npm_config_nodedir"] = node_headers()
    pm = _node_cmd(nd["manager"])
    if nd["manager"] == "npm":
        install = ["ci"] if nd.get("lockfile") in ("package-lock.json", "npm-shrinkwrap.json") else ["install", "--no-package-lock"]
        fetch = pm + install + ["--ignore-scripts", "--no-audit", "--no-fund", "--loglevel=error"]
    elif nd["manager"] == "pnpm":
        fetch = pm + ["install", "--frozen-lockfile" if nd.get("lockfile") else "--no-frozen-lockfile", "--ignore-scripts"]
    else:
        fetch = pm + ["install", "--frozen-lockfile" if nd.get("lockfile") else "--no-immutable", "--ignore-scripts"]
    has_deps = (proj / "package.json").is_file() and any(
        json.loads((proj / "package.json").read_text(encoding="utf-8", errors="replace")).get(k)
        for k in ("dependencies", "devDependencies", "optionalDependencies"))
    if has_deps:  # network, but no repo or dependency code runs (scripts disabled)
        try:
            _steps([{"argv": fetch, "cwd": str(proj)}], network=True, writable=[proj, cache], timeout=FETCH_TIMEOUT,
                   env=env, what="fetch")
        except ImportFailure:
            if nd["manager"] != "npm" or "ci" not in fetch:
                raise   # npm ci refuses lockfiles out of sync with package.json: resolve again instead
            _steps([{"argv": pm + ["install", "--no-package-lock", "--ignore-scripts", "--no-audit", "--no-fund",
                                   "--loglevel=error"], "cwd": str(proj)}],
                   network=True, writable=[proj, cache], timeout=FETCH_TIMEOUT, env=env, what="fetch")
    steps = []
    if has_deps:  # now run the dependencies' install scripts (native addons), offline
        steps.append({"argv": _node_cmd("npm") + ["rebuild", "--foreground-scripts"], "cwd": str(proj)})
    script = (plan.get("build") or {}).get("script") or nd.get("build_script")
    if script:
        steps.append({"argv": pm + ["run", script], "cwd": str(proj)})
    steps += [{"argv": c, "cwd": str(proj)} for c in (plan.get("build") or {}).get("commands", [])]
    if steps:
        _steps(steps, network=False, writable=[proj, cache], timeout=BUILD_TIMEOUT, env=env, plan=plan)
    shutil.rmtree(cache, ignore_errors=True)
    pkg = json.loads((proj / "package.json").read_text(encoding="utf-8", errors="replace"))
    return {"runtime": plan["runtime"], "package_dir": str(proj), "main": nd.get("main"), "name": pkg.get("name"),
            "bin": nd.get("bin") or {}, "readme": _readme(proj), "summary": nd.get("description") or "",
            "typescript": bool(nd.get("typescript"))}


def node_bins(build: Dict[str, Any]) -> Dict[str, List[str]]:
    proj = Path(build["package_dir"])
    return {name: [node_bin(), str((proj / rel).resolve())] for name, rel in (build.get("bin") or {}).items()
            if isinstance(rel, str) and (proj / rel).is_file()}


def _shipped_assets(src: Path, plan: Dict[str, Any]) -> bool:
    base = src / plan["root"] if plan.get("root") else src
    nd = plan.get("node") or {}
    main = nd.get("style") or nd.get("main")
    if isinstance(main, str) and (base / main).is_file() and main.endswith((".css", ".scss", ".sass", ".less")):
        return True
    return any((base / d).is_dir() and any((base / d).rglob("*.css")) for d in ("dist", "css", "build"))


def collect_assets(build: Dict[str, Any], plan: Dict[str, Any], out: Path) -> Dict[str, Any]:
    proj = Path(build["package_dir"])
    globs = plan.get("assets") or []
    pkg = json.loads((proj / "package.json").read_text(encoding="utf-8", errors="replace"))
    main = next((v for v in (pkg.get("style"), pkg.get("sass"), pkg.get("main")) if isinstance(v, str)), None)
    if not globs:
        globs = [g for d in ("dist", "build", "css", "lib") if (proj / d).is_dir()
                 for g in (f"{d}/**/*.css", f"{d}/**/*.min.js", f"{d}/**/*.js", f"{d}/**/*.woff2", f"{d}/**/*.svg")]
        if main:
            globs.append(main)
    files = []
    for p in sorted(proj.rglob("*")):
        rel = p.relative_to(proj).as_posix()
        if p.is_file() and "node_modules" not in p.parts and any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(rel, g.replace("**/", "")) for g in globs):
            files.append((rel, p))
    if not files:
        raise NeedsConfig("The build produced no assets Cognex recognizes (CSS, JavaScript bundles, fonts, SVG in "
                          "dist/, build/, css/ or the package's style/main file).",
                          [{"field": "assets", "why": "glob patterns of the built files to publish"}],
                          {"assets": ["dist/*.css"]})
    total, kept = 0, []
    dest = out / "assets"
    for rel, p in files[:MAX_ASSETS]:
        total += p.stat().st_size
        if total > MAX_ASSET_BYTES:
            break
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, dest / rel)
        kept.append({"path": rel, "bytes": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                     "content_type": mimetypes.guess_type(rel)[0] or "application/octet-stream"})
    primary = next((f["path"] for f in kept if main and f["path"] == main.lstrip("./")), None) or \
        next((f["path"] for f in kept if f["path"].endswith(".min.css")), None) or \
        next((f["path"] for f in kept if f["path"].endswith(".css")), kept[0]["path"])
    return {"assets_dir": str(dest), "assets": kept, "primary": primary}


# -- native (C / C++) ---------------------------------------------------------------------------------
def native_build(src: Path, plan: Dict[str, Any], out: Path) -> Dict[str, Any]:
    nat = plan.get("native") or {}
    proj = _copy_src(src, plan, out / "src")
    bcfg = plan.get("build") or {}
    system = bcfg.get("system") or nat.get("system")
    builddir = proj / "_cognex_build"
    # Everything is configured for, and installed into, a prefix inside this build: programs that
    # compile in where their data lives (fonts, dictionaries, templates) then find it at run time.
    prefix = proj / "_cognex_install"
    make = tool("make") or "make"
    if bcfg.get("commands"):
        steps = [{"argv": c, "cwd": str(proj)} for c in bcfg["commands"]]
    elif system == "cmake":
        if not tool("cmake"):
            raise NeedsRuntime("native", "CMake isn't installed on the build workers.", [{"field": "runtime", "why": "cmake"}])
        steps = [{"argv": [tool("cmake"), "-S", str(proj), "-B", str(builddir), "-DCMAKE_BUILD_TYPE=Release",
                           "-DBUILD_TESTING=OFF", f"-DCMAKE_INSTALL_PREFIX={prefix}", *bcfg.get("cmake_args", [])],
                  "cwd": str(proj)},
                 {"argv": [tool("cmake"), "--build", str(builddir), "--parallel", JOBS], "cwd": str(proj)},
                 {"argv": [tool("cmake"), "--install", str(builddir)], "cwd": str(proj), "optional": True}]
    elif system == "autotools":
        steps = [{"argv": [tool("autoreconf") or "autoreconf", "-fi"], "cwd": str(proj)}] if nat.get("autoreconf") \
            and not (proj / "configure").is_file() else []
        steps += [{"argv": ["sh", "./configure", f"--prefix={prefix}", *bcfg.get("cmake_args", [])], "cwd": str(proj)},
                  {"argv": [make, f"-j{JOBS}", *bcfg.get("make_args", [])], "cwd": str(proj)},
                  {"argv": [make, "install", *bcfg.get("make_args", [])], "cwd": str(proj), "optional": True}]
    else:  # plain Makefiles: the conventional prefix variables, for the build and the install
        where = [f"prefix={prefix}", f"PREFIX={prefix}"]
        steps = [{"argv": [make, f"-j{JOBS}", *where, *bcfg.get("make_args", [])], "cwd": str(proj)},
                 {"argv": [make, "install", *where, *bcfg.get("make_args", [])], "cwd": str(proj), "optional": True}]
    if not (tool("cc") or tool("gcc")) and not bcfg.get("commands"):
        raise NeedsRuntime("native", "No C/C++ compiler is installed on the build workers.",
                           [{"field": "runtime", "why": "a C/C++ toolchain (build-essential)"}])
    started = time.time()
    _steps(steps, network=False, writable=[proj], timeout=BUILD_TIMEOUT,
           env={"MAKEFLAGS": f"-j{JOBS}", **_env_for(plan)}, plan=plan)
    wanted = plan.get("executables")
    if wanted:
        exes = [proj / w for w in wanted if (proj / w).is_file()]
        if len(exes) != len(wanted):
            raise NeedsConfig("Some configured executables weren't built: "
                              + ", ".join(w for w in wanted if not (proj / w).is_file()),
                              [{"field": "executables", "why": "paths (relative to the project) of built programs"}],
                              {"executables": ["_cognex_build/tool"]})
    else:
        exes = []
        for p in proj.rglob("*"):
            rel = p.relative_to(proj).as_posix()
            if not p.is_file() or "CMakeFiles" in p.parts or p.suffix in (".so", ".a", ".o", ".dylib", ".sh", ".py") \
                    or re.search(r"\.so(\.\d+)+$", p.name) or ".libs" in p.parts or ".deps" in p.parts:
                continue
            if p.stat().st_mtime < started - 1 or not os.access(p, os.X_OK):
                continue
            with open(p, "rb") as fh:
                if fh.read(4) != b"\x7fELF":
                    continue
            if re.search(r"(?i)(^|[/_-])(test|tests|bench|benchmark|example|fuzz)", rel):
                continue
            exes.append(p)
        # the installed copy (next to its data) wins over the one in the build tree
        exes.sort(key=lambda p: (prefix not in p.parents, len(p.parts)))
        seen, unique = set(), []
        for p in exes:
            if p.name not in seen:
                seen.add(p.name)
                unique.append(p)
        exes = unique
    libs = [p.relative_to(proj).as_posix() for p in proj.rglob("*") if (p.suffix in (".so", ".a") or
            re.search(r"\.so(\.\d+)+$", p.name)) and "CMakeFiles" not in p.parts][:20]
    return {"runtime": "native", "package_dir": str(proj), "executables": {p.name: str(p) for p in exes[:20]},
            "libraries": libs, "readme": _readme(proj), "summary": ""}


# -- HTTP services ------------------------------------------------------------------------------------
def service_build(src: Path, plan: Dict[str, Any], out: Path, pins: Optional[List[str]]) -> Dict[str, Any]:
    from app.imports import services
    svc = plan["service"]
    cfg = (plan.get("config") or {}).get("service") or {}
    if svc["runtime"] == "node":
        info = node_build(src, {**plan, "runtime": "node"}, out)
        app_dir = Path(info["package_dir"])
        start = cfg.get("start") or services.node_start(app_dir, plan["node"])
        if not start:
            raise NeedsConfig("Cognex couldn't tell how to start this Node.js server (no start script or main file).",
                              [{"field": "service.start", "why": "the command that starts the server on $PORT"}],
                              {"service": {"start": ["node", "server.js"]}})
        return {**info, "runtime": "service", "service_runtime": "node", "app_dir": str(app_dir), "paths": [],
                "start": start, "env": cfg.get("env") or {}, "scratch_root": str(_scratch())}
    proj = _copy_src(src, plan, out / "src")
    site = out / "site"
    site.mkdir()
    reqs = list((plan.get("python") or {}).get("requires") or [])
    if not reqs and (proj / "setup.py").is_file():
        reqs = packaging._setup_py((proj / "setup.py").read_text(encoding="utf-8", errors="replace")).get("install_requires") or []
        reqs = reqs if isinstance(reqs, list) else []
    reqs = packaging._clean_reqs([r for r in reqs if isinstance(r, str) and not r.startswith("python")])
    reqs += list(plan.get("extra_requirements") or [])
    if pins:
        installer.reinstall(pins, site)
    new_pins = pins or installer.install(reqs, site)
    app = svc.get("app") or {}
    app_dir = proj / app.get("src_root", "") if app.get("src_root") else proj
    return {"runtime": "service", "service_runtime": "python", "app_dir": str(app_dir), "paths": [str(site)],
            "pins": new_pins, "start": cfg.get("start") or services.python_start(app), "env": cfg.get("env") or {},
            "readme": _readme(proj), "summary": "", "scratch_root": str(_scratch()), "app": app}


# -- generated examples and wrappers (synth.py writes them; only the sandbox runs them) ----------------
SYNTH_CODES = ("choose_operation", "no_callable_function", "unsupported_input", "unsupported_output", "test_failed")


def _synthesize(plan: Dict[str, Any], build: Dict[str, Any], res: Dict[str, Any],
                goal: Optional[str]) -> Dict[str, Any]:
    """No documented use case (or a goal to meet): ask for examples, test them in the sandbox, then fall
    back to a generated wrapper whose every example passes. Returns the first that works, else `res`
    (with what was tried added to it)."""
    from app.imports import synth
    if not synth.enabled():
        return res
    if goal and res.get("ok") and _meets_goal(res, goal):
        return res
    readme, context = build.get("readme") or "", res.get("context") or []
    if not goal and repodocs.requirements(Path(build["run_cwd"]) if build.get("run_cwd") else None, readme):
        return res   # the repo says it needs something workers don't have (a GPU, folders): report that instead
    tried = list(res.get("tried") or [])
    run = lambda extra: sandbox.run("discover", {"module": build["module"], "repo_name": plan.get("repo_name", ""),  # noqa: E731
                                                 "readme": "", "docs": [], "skip_docs": True, **extra,
                                                 "time_budget": _discover_timeout(plan) - 30, **_py_ctx(build)},
                                    paths=build["paths"], timeout=_discover_timeout(plan), scratch_root=_scratch(),
                                    memory_mb=_mem(plan))
    report: List[Dict[str, Any]] = []   # every generated example and wrapper: its code and what happened
    others: List[Dict[str, str]] = []   # with a goal: the other examples, tried only after everything for the goal

    def try_examples(batch: List[Dict[str, str]], round_) -> Optional[Dict[str, Any]]:
        got = run({"synth": batch})
        outcomes = {g.get("example"): str(g.get("outcome") or "") for g in got.get("generated") or []
                    if isinstance(g, dict)}
        for k, ex in enumerate(batch):
            report.append({"kind": "example", "round": round_, "operation": ex["operation"],
                           "code": ex["code"][:4000], "check": ex["check"][:1000],
                           "outcome": (outcomes.get(k + 1) or str(got.get("reason") or "not reached"))[:800]})
        if got.get("ok"):
            got["generated"] = report
            return got
        tried.extend(list(got.get("tried") or [got.get("reason") or "the generated examples didn't work"])[:6])
        return None

    for round_ in (1, 2):   # examples; once more with what went wrong
        examples = synth.examples(build["module"], goal, readme, context, tried)
        if not examples:
            tried.append("no examples could be generated")
            break
        if goal:   # only the example written for the goal (the first) may become the operation now
            others += examples[1:]
            examples = examples[:1]
        got = try_examples(examples, round_)
        if got:
            return got
    for attempt in (1, 2):   # a wrapper; once more with what went wrong
        code = synth.wrapper(build["module"], goal, readme, context, tried)
        if not code:
            tried.append("no wrapper could be generated")
            break
        got = run({"wrapper": code})
        failures = [str(f) for f in got.get("failures") or []]
        report.append({"kind": "wrapper", "attempt": attempt, "code": code[:6000],
                       "outcome": ("became the operation" if got.get("ok") else
                                   "; ".join(failures) or str(got.get("reason") or "it didn't work"))[:1200]})
        if got.get("ok"):
            got["wrapper"] = code
            got["generated"] = report
            return got
        tried += (failures or [got.get("reason") or "the generated wrapper didn't work"])[:4]
    if others and not res.get("ok"):   # nothing does the goal and nothing documented works: the alternatives
        got = try_examples(others[:3], "other")
        if got:
            return got
    if res.get("ok"):   # the goal couldn't be met: keep the documented use case
        return {**res, "generated": report}
    out = dict(res)
    out["generated"] = report
    out["tried"] = tried[-10:]
    out["reason"] = (str(res.get("reason") or "") + " Generated examples and a generated wrapper were also "
                     "tried: " + "; ".join(t[:160] for t in tried[-4:]))[:1500]
    return out


def _report_of(res: Dict[str, Any]) -> bool:
    """The trusted side's report of generated code (code + outcome), not the sandbox's own summary."""
    g = res.get("generated")
    return isinstance(g, list) and bool(g) and all(isinstance(x, dict) and "code" in x for x in g)


GOAL_STOPWORDS = {"from", "with", "into", "onto", "over", "under", "between", "using", "through", "that", "this",
                  "these", "those", "each", "list", "lists", "some", "many", "data", "given", "their", "your", "make",
                  "find", "create", "compute", "calculate", "return", "returns", "about", "where", "which", "what",
                  "when", "then", "than", "them", "they", "have", "will", "would", "should", "also", "only", "just",
                  "like", "more", "most", "other", "such", "very", "value", "values", "input", "inputs", "output"}


def _meets_goal(res: Dict[str, Any], goal: str) -> bool:
    """A documented use case already named for what the goal asks: the goal's first content word, its
    action (goal "pagerank on edges" -> op "pagerank"; goal "solve a vehicle routing problem ... total cost"
    is not met by "penalised_cost", which only shares a later word)."""
    words = [w for w in re.findall(r"[a-z]{4,}", goal.lower()) if w not in GOAL_STOPWORDS]
    if not words:
        return False
    name = re.sub(r"[^a-z]", " ", str(res.get("function") or "").lower())
    return words[0] in name.split() or words[0] == name.replace(" ", "")


# -- discovery: one entry point per runtime -----------------------------------------------------------
def discover(plan: Dict[str, Any], build: Dict[str, Any], entry_point: Optional[str],
             goal: Optional[str] = None) -> Dict[str, Any]:
    """The operation to register: {"spec": how to call it, input_schema, sample_inputs, sample_output, ...}."""
    op = plan.get("operation")
    entry = entry_point or plan.get("entry_point")
    runtime = plan["runtime"]
    if runtime == "frontend" or (op and op["kind"] == "asset"):
        assets = build["assets"]
        paths = [a["path"] for a in assets]
        rebuilt = build.get("rebuilt", True)
        spec = {"kind": "asset", "assets_dir": build["assets_dir"], "assets": assets,
                "assets_source": "rebuilt from source" if rebuilt else
                "shipped with the package (the build failed: " + str(build.get("build_error") or "")[:200] + ")"}
        primary = call_asset(spec, {"path": build["primary"]})   # read it in full and check it...
        body = primary.get("content") or primary.get("content_base64") or ""
        if not primary.get("bytes") or not body:
            raise ImportFailure("test_failed", f"The main asset {build['primary']} is empty.")
        if build["primary"].endswith(".css") and not re.search(r"[{}]", body[:200_000]):
            raise ImportFailure("test_failed", f"The main stylesheet {build['primary']} doesn't contain CSS rules.")
        spec["verified_asset"] = {k: primary[k] for k in ("path", "bytes", "sha256", "content_type")}  # ...keep a summary
        sample = {}  # the sample is the asset listing: small, whatever the size of the stylesheets
        return {"spec": spec, "function": "assets", "summary": (build.get("summary") or "Built frontend assets"),
                "input_schema": {"type": "object", "properties": {"path": {"enum": paths, "description":
                                 "Asset to return; omit to list all assets"}}},
                "sample_inputs": sample, "sample_output": call_asset(spec, sample), "signature": "assets(path?)"}
    if op and op["kind"] == "command" or (runtime == "native"):
        return _discover_command(plan, build, op, entry)
    if runtime == "python":
        if op and op["kind"] == "function":
            return _verify_configured(plan, build, op, "chain",
                                      {"kind": "chain", "target": op["target"], "args": op.get("args", {}),
                                       "positional": op.get("positional", []), "then": op.get("then", [])})
        if entry and entry in (build.get("scripts") or {}):   # the user chose one of its command-line programs
            return _discover_command(plan, build, None, entry)
        if not build.get("module"):  # several top-level modules: the first one that has a usable function
            mods = build.get("modules") or []
            for m in mods[:6]:
                probe = sandbox.run("discover", {"module": m, "repo_name": plan.get("repo_name", ""),
                                                 "readme": build.get("readme"), "entry_point": entry,
                                                 **_py_ctx(build)},
                                    paths=build["paths"], timeout=_discover_timeout(plan), scratch_root=_scratch(),
                                    memory_mb=_mem(plan))
                if probe.get("ok"):
                    build = {**build, "module": m}
                    break
        if not build.get("module"):
            raise NeedsConfig("The built package contains several top-level modules (" + ", ".join(mods[:8])
                              + "); Cognex couldn't tell which one is the library.",
                              [{"field": "package", "why": "the module to import"}], {"package": mods[0] if mods else "name"},
                              candidates=mods[:10])
        docs = repodocs.examples(Path(build["run_cwd"])) if build.get("run_cwd") else []   # examples/, docs/...
        for _ in range(MAX_UNDECLARED + 1):   # imports it never declared: install them and look again
            res = sandbox.run("discover", {"module": build["module"], "repo_name": plan.get("repo_name", ""),
                                           "readme": build.get("readme"), "entry_point": entry, "docs": docs,
                                           "time_budget": _discover_timeout(plan) - 30, **_py_ctx(build)},
                              paths=build["paths"], timeout=_discover_timeout(plan), scratch_root=_scratch(),
                              memory_mb=_mem(plan))
            if res.get("ok") or not res.get("missing_module") or not _install_undeclared(build, res["missing_module"]):
                break
        if not entry and (goal or (not res.get("ok") and res.get("code") in SYNTH_CODES)):
            res = _synthesize(plan, build, res, goal)   # generated examples, then a generated wrapper
        if not res.get("ok") and res.get("code") in ("no_callable_function", "multiple_entry_points", "choose_operation",
                                                       "unsupported_input") and build.get("scripts") and not entry:
            try:  # a command-line tool: fall back to its documented commands
                return _discover_command(plan, build, None, None)
            except ImportFailure as cli_failure:
                if res.get("code") == "no_callable_function":
                    raise  # nothing to call but the tool: its failure (exit code, stderr) is the blocker
        if not res.get("ok") and res.get("code") == "choose_operation":
            raise NeedsConfig(str(res.get("reason")), [{"field": "entry_point", "why": "the function, method "
                                                        "(Class.method) or documented example to expose"}],
                              {"entry_point": (res.get("candidates") or ["name"])[0]}, code="choose_operation",
                              candidates=(res.get("candidates") or [])[:12], tried=(res.get("tried") or [])[:10],
                              **({"generated": res["generated"]} if isinstance(res.get("generated"), list)
                                 and res["generated"] and isinstance(res["generated"][0], dict)
                                 and "code" in res["generated"][0] else {}),
                              operations=[{k: str(o.get(k) or "")[:200] for k in ("name", "signature", "summary")}
                                          for o in (res.get("operations") or []) if isinstance(o, dict)][:12],
                              ranking=[{"name": str(r.get("name"))[:120], "score": r.get("score"),
                                        "why": [str(w)[:80] for w in (r.get("why") or [])][:8]}
                                       for r in (res.get("ranking") or []) if isinstance(r, dict)][:10])
        if not res.get("ok") and res.get("code") in ("no_callable_function", "unsupported_input", "unsupported_output",
                                                       "multiple_entry_points"):
            raise NeedsConfig(str(res.get("reason")), [{"field": "operation" if res.get("code") != "multiple_entry_points"
                                                        else "entry_point",
                                                        "why": "which function to call and how to turn JSON into its "
                                                               "arguments (and its result into JSON)"}],
                              {"operation": {"kind": "function", "target": f"{build['module']}:function_name",
                                             "args": {"param": "{input_name}"}, "then": [],
                                             "input_schema": {"type": "object", "properties": {"input_name": {}},
                                                              "required": ["input_name"]},
                                             "sample_inputs": {"input_name": "..."}}} if res.get("code") != "multiple_entry_points"
                              else {"entry_point": (res.get("candidates") or ["name"])[0]},
                              code=str(res.get("code")),
                              **({"candidates": res["candidates"][:10]} if isinstance(res.get("candidates"), list) else {}))
        res = _discovered(res)
        if res.get("kind") == "workflow":   # a documented use case, replayed with the caller's values
            return {"spec": {"kind": "workflow", "module": res["module"], "function": res["function"],
                             "program": res["program"], "params": res["params"],
                             **({"path": str(res["path"])[:40]} if res.get("path") else {}),
                             **({"wrapper": res["wrapper"]} if isinstance(res.get("wrapper"), str) else {}),
                             **({"generated": res["generated"]} if _report_of(res) else {}),
                             **({"entry_point_ignored": str(res["entry_point_ignored"])[:200]}
                                if res.get("entry_point_ignored") else {}),
                             **({"package_source": build["package_source"]} if build.get("package_source") else {})},
                    "function": res["function"], "summary": res.get("summary") or build.get("summary") or "",
                    "input_schema": res["input_schema"], "sample_inputs": res["sample_inputs"],
                    "sample_output": res["sample_output"], "signature": res.get("signature"), "_raw": res}
        alternatives = [c["name"] for c in res.get("candidates") or [] if isinstance(c, dict) and c.get("name") != res["function"]]
        return {"spec": {"kind": "function", "module": res["module"], "function": res["function"], "params": res["params"],
                         **({"path": str(res["path"])[:40]} if res.get("path") else {}),
                         **({"init": res["init"]} if isinstance(res.get("init"), dict) else {}),
                         **({"alternatives": alternatives[:9]} if alternatives and not entry else {}),
                         **({"entry_point_ignored": str(res["entry_point_ignored"])[:200]} if res.get("entry_point_ignored") else {}),
                         **({"package_source": build["package_source"]} if build.get("package_source") else {})},
                "function": res["function"], "summary": res.get("summary") or build.get("summary") or "",
                "input_schema": res["input_schema"], "sample_inputs": res["sample_inputs"],
                "sample_output": res["sample_output"], "signature": res.get("signature"), "_raw": res}
    if runtime == "node":
        if op and op["kind"] == "function":
            spec = {"kind": "node", "function": op["target"].split(".")[0], "path": op["target"].split(".")[1:],
                    "positional": op.get("positional", []), "package_dir": build["package_dir"], "main": build["main"],
                    "typescript": build.get("typescript")}
            return _verify_configured(plan, build, op, "node", spec)
        res = sandbox.run("node", _node_payload(build, {"mode": "discover", "readme": build.get("readme"),
                                                         "entry_point": entry, "repo_name": plan.get("repo_name")}),
                          paths=[], timeout=DISCOVER_TIMEOUT, scratch_root=_scratch(), memory_mb=max(8192, _mem(plan)))
        if not res.get("ok") and build.get("bin") and not entry:
            try:
                return _discover_command(plan, build, None, None)
            except ImportFailure:
                if res.get("code") in ("no_callable_function", "import_failed"):
                    raise  # a command-line package: the tool's failure (exit code, stderr) is the blocker
        res = _discovered(res)
        return {"spec": {"kind": "node", "function": res["function"], "params": res["params"],
                         "package_dir": build["package_dir"], "main": res.get("entry") or build["main"],
                         "typescript": build.get("typescript")},
                "function": res["function"] if res["function"] != "default" else (build.get("name") or "default"),
                "summary": build.get("summary") or "", "input_schema": res["input_schema"],
                "sample_inputs": res["sample_inputs"], "sample_output": res["sample_output"],
                "signature": f"{res['function']}({', '.join(res['params'])})"}
    if runtime == "service":
        from app.imports import services
        pages = repodocs.examples(Path(build["app_dir"])) if build.get("app_dir") else []
        build["docs_text"] = "\n".join([build.get("readme") or ""] + [d.get("text") or "" for d in pages])
        for _ in range(MAX_UNDECLARED + 1):   # a service that needs a module it never declared: install, retry
            try:
                res = services.discover(plan, build, entry, memory_mb=max(4096, _mem(plan)))
                break
            except ImportFailure as exc:
                need = _missing_from_log(" ".join([exc.reason, str((exc.details or {}).get("log_tail") or "")]))
                if exc.code != "service_failed" or not need or not _install_undeclared(build, *need):
                    raise
        res["function"] = re.sub(r"[^A-Za-z0-9_]+", "_", res["function"]).strip("_")[:60] or "endpoint"
        return res
    raise NeedsRuntime(runtime, f"Cognex has no {runtime} runtime yet.", [{"field": "runtime", "why": runtime}])


FILE_URL_MAX = 50 * 1024 * 1024
FILE_CONVERTERS = ("file", "pil", "fileobj:r", "fileobj:rb", "image:rgb", "image:bgr")


def _public_https(url: str) -> bool:
    import ipaddress
    import socket
    import urllib.parse
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or not u.hostname:
        return False
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(u.hostname, u.port or 443)}
    except OSError:
        return False
    return bool(addrs) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs)


def _fetch_file_inputs(spec: Dict[str, Any], inputs: Dict[str, Any]) -> Dict[str, Any]:
    """File inputs given as https:// URLs: downloaded here (public hosts only, size-limited) and passed
    to the sandbox as base64, since calls run without network access."""
    import base64
    import urllib.parse
    import urllib.request
    out = dict(inputs)
    for p in spec.get("params") or []:
        v = inputs.get(p.get("name"))
        if p.get("convert") not in FILE_CONVERTERS or not (isinstance(v, str) and v.startswith(("http://", "https://"))):
            continue
        if not _public_https(v):
            raise ImportFailure("invalid_input", f"input '{p['name']}': only public https:// URLs can be fetched")
        try:
            with urllib.request.urlopen(urllib.request.Request(v, headers={"User-Agent": "Cognex/1.0"}),  # noqa: S310
                                        timeout=60) as r:
                if not _public_https(r.geturl()):
                    raise ImportFailure("invalid_input", f"input '{p['name']}': the URL redirected off the public web")
                data = r.read(FILE_URL_MAX + 1)
        except OSError as exc:
            raise ImportFailure("invalid_input", f"input '{p['name']}': the file couldn't be downloaded ({exc})"[:300]) from None
        if len(data) > FILE_URL_MAX:
            raise ImportFailure("invalid_input", f"input '{p['name']}': the file is larger than 50 MB")
        name = Path(urllib.parse.urlparse(v).path).name or "input.bin"
        out[p["name"]] = {"base64": base64.b64encode(data).decode(), "filename": name}
    return out


def _discover_timeout(plan: Dict[str, Any]) -> int:
    return max(DISCOVER_TIMEOUT, profiles.get(plan.get("profile", "standard"))["call_timeout_max"])


def _mem(plan_or_spec: Dict[str, Any]) -> int:
    return profiles.get(plan_or_spec.get("profile", "standard"))["call_memory_mb"]


def _node_payload(build: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    return {"node": node_bin(), "app_dir": str(ROOT), "package_dir": build["package_dir"], "main": build.get("main"),
            "package_name": build.get("name"), "typescript": build.get("typescript"), **extra}


def bins_for(build: Dict[str, Any]) -> Dict[str, List[str]]:
    if build["runtime"] == "python":
        return python_bins(build)
    if build["runtime"] in ("node", "frontend"):
        return node_bins(build)
    return {name: [path] for name, path in (build.get("executables") or {}).items()}


def _cmd_env(build: Dict[str, Any]) -> Dict[str, str]:
    return {"PYTHONPATH": os.pathsep.join(build["paths"])} if build["runtime"] == "python" else {}


def _discover_command(plan, build, op, entry) -> Dict[str, Any]:
    bins = bins_for(build)
    if op and op["kind"] == "command":
        spec = {"kind": "command", "argv": op["argv"], "stdin": op.get("stdin"), "output": op.get("output", "stdout"),
                "bins": bins, "env": _cmd_env(build)}
        return _verify_configured(plan, build, op, "command", spec)
    if not bins:
        libs = build.get("libraries") or []
        raise NeedsConfig("The build produced no executable program to run" + (f" (only libraries: {', '.join(libs[:5])})"
                                                                               if libs else "") + ".",
                          [{"field": "executables", "why": "the built program(s) to expose"}] +
                          ([{"field": "runtime", "why": "calling a C/C++ library directly needs language bindings "
                                                        "(a new runtime); a command-line program works today"}] if libs else []),
                          {"executables": ["_cognex_build/program"]})
    res = sandbox.run("cli_discover", {"bins": bins, "readme": build.get("readme"), "entry_point": entry,
                                       "env": _cmd_env(build), "repo_name": plan.get("repo_name")},
                      paths=[], timeout=DISCOVER_TIMEOUT, scratch_root=_scratch(), memory_mb=_mem(plan))
    if not res.get("ok") and not entry and not res.get("examples_tried"):
        # no documented command ran: ask which program is the operation (it is then tried as a filter)
        raise NeedsConfig(str(res.get("reason")) + ". Choose the program to expose (entry_point): "
                          + ", ".join(sorted(bins)[:10]) + ".",
                          [{"field": "entry_point", "why": "the command-line program to expose"}],
                          {"entry_point": sorted(bins)[0]}, code="choose_operation", candidates=sorted(bins)[:12],
                          tried=res.get("tried") or [])
    if not res.get("ok"):
        name = sorted(bins)[0]
        raise NeedsConfig(str(res.get("reason")), [{"field": "operation", "why": f"the command line to run "
                                                     f"({', '.join(sorted(bins))}) with a sample input"}],
                          {"operation": {"kind": "command", "argv": [f"{{bin:{name}}}", "{args...}"], "stdin": "{stdin}",
                                         "input_schema": {"type": "object", "properties": {
                                             "args": {"type": "array", "items": {"type": "string"}},
                                             "stdin": {"type": "string"}}},
                                         "sample_inputs": {"args": ["--version"]}}},
                          executables=sorted(bins), tried=res.get("tried") or [])  # incl. exit codes + stderr
    spec = {"kind": "command", "argv": [f"{{bin:{res['bin']}}}", "{args...}"], "stdin": "{stdin}",
            "output": res.get("output") or "stdout", "bins": {res["bin"]: bins[res["bin"]]}, "env": _cmd_env(build)}
    return {"spec": spec, "function": res["bin"], "summary": build.get("summary") or f"Run the {res['bin']} command",
            "input_schema": {"type": "object", "properties": {
                "args": {"type": "array", "items": {"type": "string"}, "description": f"Command-line arguments for {res['bin']}"},
                "stdin": {"type": "string", "description": "Text sent to standard input"}}},
            "sample_inputs": res["sample_inputs"], "sample_output": res["sample_output"],
            "signature": f"{res['bin']} [args...] < stdin" + (" (standard-input filter)" if res.get("filter") else "")}


def _verify_configured(plan, build, op, mode: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    """A configured operation: run its sample input through the production path and check it."""
    if "sample_inputs" not in op or "input_schema" not in op:
        raise NeedsConfig("The configured operation needs an input_schema and sample_inputs to test it with.",
                          [{"field": "operation.input_schema", "why": "the JSON inputs"},
                           {"field": "operation.sample_inputs", "why": "a real input to test before Ready"}],
                          {"operation": {**op, "input_schema": {"type": "object", "properties": {}},
                                         "sample_inputs": {}}})
    out = call({**spec, "profile": plan.get("profile", "standard")}, build, op["sample_inputs"], DISCOVER_TIMEOUT)
    if not out.get("ok"):
        raise ImportFailure(str(out.get("code") or "test_failed") if out.get("code") in
                            ("unsupported_output", "timeout") else "test_failed",
                            f"Test call with the configured sample inputs failed: {out.get('error') or out.get('reason')}"[:900])
    if "expected_output" in op:
        from app.imports.runner import _close
        got = out["output"]
        want = op["expected_output"]
        if not (_close(got, want) or _close(got.get("result"), want) or _close(got.get("stdout", "").strip(), want)):
            raise ImportFailure("test_failed", f"Test call returned {json.dumps(got)[:200]} but the configuration "
                                               f"expects {json.dumps(want)[:200]}.")
    fn = op.get("name") or (spec.get("function") if mode == "node" else str(op.get("target", "run")).split(":")[-1].split(".")[-1]
                            if mode == "chain" else "run")
    return {"spec": spec, "function": fn, "summary": op.get("summary") or build.get("summary") or f"Run {fn}",
            "input_schema": op["input_schema"], "sample_inputs": op["sample_inputs"], "sample_output": out["output"],
            "signature": op.get("target") or " ".join(op.get("argv", [])), "long_running": op.get("long_running"),
            "timeout": op.get("timeout")}


# -- calling ------------------------------------------------------------------------------------------
def call_asset(spec: Dict[str, Any], inputs: Dict[str, Any]) -> Dict[str, Any]:
    """Assets are static files: read directly (nothing executes)."""
    import base64
    files = {a["path"]: a for a in spec["assets"]}
    path = inputs.get("path")
    if not path:
        return {"assets": list(files.values())}
    if path not in files:
        from app.errors import OperationError
        raise OperationError(f"unknown asset '{path}'")
    data = (Path(spec["assets_dir"]) / path).read_bytes()
    meta = files[path]
    text = meta["content_type"].startswith("text/") or path.endswith((".css", ".js", ".svg", ".map", ".json"))
    return {**meta, **({"content": data.decode("utf-8", "replace")} if text else
                       {"content_base64": base64.b64encode(data).decode()})}


def call(spec: Dict[str, Any], build: Dict[str, Any], inputs: Dict[str, Any], timeout: float,
         on_start=None) -> Dict[str, Any]:
    """One production call (untrusted code runs in a fresh sandbox): {"ok", "output"} or an error."""
    kind = spec.get("kind", "function")
    if kind == "asset":  # static files: read directly; a successful read is a started (billed) operation
        output = call_asset(spec, inputs)
        if on_start is not None:
            on_start()
        return {"ok": True, "output": output}
    mem = _mem(spec)
    if kind in ("function", "workflow"):
        try:
            inputs = _fetch_file_inputs(spec, inputs)
        except ImportFailure as exc:
            return {"ok": False, "error_type": "invalid_input", "error": exc.reason}
        return sandbox.run("call", {"spec": spec, "inputs": inputs, **_py_ctx(build)}, paths=build["paths"], timeout=timeout,
                           scratch_root=_scratch(), on_start=on_start, memory_mb=mem)
    if kind == "chain":
        return sandbox.run("chain", {"spec": spec, "inputs": inputs, **_py_ctx(build)}, paths=build["paths"], timeout=timeout,
                           scratch_root=_scratch(), on_start=on_start, memory_mb=mem)
    if kind == "node":
        return sandbox.run("node", _node_payload(build, {"mode": "call", "spec": spec, "inputs": inputs,
                                                         "timeout": timeout}),
                           paths=[], timeout=timeout + 5, scratch_root=_scratch(), on_start=on_start,
                           memory_mb=max(8192, mem))
    if kind == "command":
        return sandbox.run("command", {"spec": spec, "inputs": inputs, "timeout": timeout}, paths=[],
                           timeout=timeout + 5, scratch_root=_scratch(), on_start=on_start, memory_mb=mem)
    if kind == "http":
        from app.imports import services
        return services.call(spec, build, inputs, timeout, on_start=on_start, memory_mb=mem)
    return {"ok": False, "error_type": "operation_failed", "error": f"unknown operation kind {kind}"}


MAX_UNDECLARED = 8
# import name -> PyPI name, where they differ (everything else: the import name itself)
IMPORT_TO_DIST = {"cv2": "opencv-python-headless", "PIL": "pillow", "sklearn": "scikit-learn", "skimage": "scikit-image",
                  "yaml": "pyyaml", "bs4": "beautifulsoup4", "Crypto": "pycryptodome", "dateutil": "python-dateutil",
                  "attr": "attrs", "jwt": "pyjwt", "dotenv": "python-dotenv", "serial": "pyserial", "fitz": "pymupdf",
                  "docx": "python-docx", "pptx": "python-pptx", "multipart": "python-multipart", "OpenGL": "PyOpenGL",
                  "Levenshtein": "levenshtein", "google": "protobuf", "magic": "python-magic", "git": "gitpython",
                  "lxml": "lxml", "mpl_toolkits": "matplotlib", "pkg_resources": "setuptools", "osgeo": "gdal",
                  "Bio": "biopython", "sentencepiece": "sentencepiece", "einops": "einops", "timm": "timm",
                  "huggingface_hub": "huggingface-hub", "faiss": "faiss-cpu", "igraph": "igraph", "zmq": "pyzmq",
                  "usb": "pyusb", "win32api": "pywin32", "wx": "wxpython", "gi": "pygobject", "MySQLdb": "mysqlclient",
                  "psycopg2": "psycopg2-binary", "tensorflow_hub": "tensorflow-hub", "skbuild": "scikit-build"}


def _missing_from_log(text: str) -> Optional[Tuple[str, Optional[str]]]:
    """(module, PyPI name or None) for a missing Python module named in an error: a ModuleNotFoundError,
    or a library's own "pip install X" hint (e.g. FastAPI forms need python-multipart)."""
    m = re.search(r"No module named '([A-Za-z_][\w]*)", text)
    if m:
        return m.group(1), None
    m = re.search(r"pip install ([A-Za-z0-9][A-Za-z0-9._-]{0,80})(?![\w\[])", text)
    if m:
        return m.group(1).replace("-", "_"), m.group(1)
    return None


def _install_undeclared(build: Dict[str, Any], module: str, dist: Optional[str] = None) -> bool:
    """A module the code imports but the repo never declared: install it from PyPI (wheels) into the
    build's dependency folder and record its pins, so rebuilds get it too."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,80}", module or "") or module in (build.get("undeclared") or []):
        return False
    site = next((p for p in build.get("paths", []) if Path(p).name == "site"), None)
    if not site:
        return False
    try:
        pins = installer.install([dist or IMPORT_TO_DIST.get(module, module.replace("_", "-"))], Path(site),
                                 skip_satisfied=False)
    except ImportFailure:
        return False
    build["pins"] = sorted(set(build.get("pins") or []) | set(pins))
    build["undeclared"] = (build.get("undeclared") or []) + [module]
    if build.get("key"):
        info = builds_dir() / build["key"] / "build.json"
        if info.is_file():
            info.write_text(json.dumps(build))
    return True


def _with_weights(proj: Path, out: Path, plan: Dict[str, Any]) -> Dict[str, Any]:
    """Model weights the code loads at run time, downloaded now (calls run offline)."""
    w = weights.fetch(proj, out, plan.get("profile", "standard"))
    return {"run_env": w["env"], "run_cwd": str(proj), "weights": w["downloaded"], "weights_skipped": w["skipped"]}


def _py_ctx(build: Dict[str, Any]) -> Dict[str, Any]:
    """Environment + working directory Python code runs with (weight caches, the repo folder)."""
    return {"run_env": build.get("run_env") or {}, "run_cwd": build.get("run_cwd")}


def build(src: Path, plan: Dict[str, Any], commit: str, pins: Optional[List[str]] = None) -> Tuple[str, Dict[str, Any], bool]:
    """Build (or reuse) the project; returns (build key, build info, reused)."""
    key = build_key(plan, commit, src)

    def make(tmp: Path) -> Dict[str, Any]:
        rt = plan["runtime"]
        if rt == "python":
            info = python_build(src, plan, tmp, commit, pins)
            info.update(_with_weights(tmp / "src", tmp, plan))
        elif rt in ("node", "frontend"):
            try:
                info = node_build(src, plan, tmp)
            except ImportFailure as exc:
                if rt != "frontend" or not _shipped_assets(src, plan):
                    raise
                # the build didn't run here, but the package ships its built CSS: publish that, and say so
                shutil.rmtree(tmp / "src", ignore_errors=True)
                proj = _copy_src(src, plan, tmp / "src")
                info = {"runtime": "frontend", "package_dir": str(proj), "main": plan["node"].get("main"),
                        "name": plan["node"].get("name"), "bin": {}, "readme": _readme(proj),
                        "summary": plan["node"].get("description") or "", "typescript": False,
                        "rebuilt": False, "build_error": exc.reason[:300]}
            if rt == "frontend" or (plan.get("operation") or {}).get("kind") == "asset":
                info.update(collect_assets(info, plan, tmp))
        elif rt == "native":
            info = native_build(src, plan, tmp)
        elif rt == "service":
            info = service_build(src, plan, tmp, pins)
        else:
            raise NeedsRuntime(rt, f"Cognex has no {rt} runtime yet.", [{"field": "runtime", "why": rt}])
        info["key"] = key
        return info

    _, info, reused = ensure_build(key, make)
    return key, info, reused
