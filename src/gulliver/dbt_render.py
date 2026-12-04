"""Read a dbt project without dbt: project macros and vars for the sandboxed renderer, and dbt's own compiled SQL.

  render_model()    render one model with jinja_lite (project macros from `macros/`, `vars:` from dbt_project.yml);
                    returns None when the model needs Jinja that is outside the safe subset, so the caller keeps
                    the older shim that strips the Jinja
  compiled_twin()   the file dbt wrote for a model under `target/compiled` (`--compiled DIR`)

Only files inside the project folder are read; nothing is executed.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import jinja_lite

MAX_PARENTS = 10           # folders to walk up when looking for dbt_project.yml
MAX_MACRO_FILES = 500
MAX_FILE_BYTES = 1_000_000


@dataclass
class Project:
    root: Path
    name: str = ""
    variables: dict[str, Any] = field(default_factory=dict)
    macros: dict[str, jinja_lite.Macro] = field(default_factory=dict)


_CACHE: dict[str, tuple[tuple, Project]] = {}
_CACHE_MAX = 16


def find_root(path: str | os.PathLike[str]) -> Path | None:
    """The nearest folder at or above `path` that holds a dbt_project.yml."""
    try:
        here = Path(path).resolve()
    except OSError:
        return None
    if here.is_file():
        here = here.parent
    for _ in range(MAX_PARENTS):
        if (here / "dbt_project.yml").is_file():
            return here
        if here.parent == here:
            break
        here = here.parent
    return None


def _read(path: Path) -> str | None:
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_FILE_BYTES:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


_KEY = re.compile(r"^( *)([A-Za-z_][A-Za-z0-9_+-]*) *:(.*)$")


def _scalar(text: str) -> tuple[Any, bool]:
    """One YAML scalar: a quoted or bare string, a number, true/false/null. Anything else is not read (None, False)."""
    text = text.strip()
    if not text:
        return None, False
    if text[0] in "'\"":
        end = text.find(text[0], 1)
        if end < 0:
            return None, False
        return text[1:end], True
    if text[0] in "[{&*|>!":
        return None, False
    hash_at = text.find(" #")
    if hash_at >= 0:
        text = text[:hash_at].strip()
    low = text.lower()
    if low in ("true", "false"):
        return low == "true", True
    if low in ("null", "~"):
        return None, True
    try:
        return int(text), True
    except ValueError:
        pass
    try:
        return float(text), True
    except ValueError:
        return text, True


def read_project_yaml(text: str) -> tuple[str, dict[str, Any], list[str]]:
    """(project name, vars, macro paths) from a dbt_project.yml. A small reader for these three keys only, not a
    YAML parser: scalar `vars` (top level and one project level down) and a flow list of macro paths."""
    name = ""
    variables: dict[str, Any] = {}
    scoped: dict[str, Any] = {}
    macro_paths = ["macros"]
    in_vars = False
    base_indent = -1
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = _KEY.match(raw)
        if m is None:
            continue
        indent, key, rest = len(m.group(1)), m.group(2), m.group(3)
        if indent == 0:
            in_vars = key == "vars"
            base_indent = -1
            if key == "name":
                value, ok = _scalar(rest)
                name = str(value) if ok and value is not None else ""
            elif key == "macro-paths":
                found = re.findall(r"['\"]([^'\"]+)['\"]", rest)
                if found:
                    macro_paths = found[:10]
            continue
        if not in_vars:
            continue
        if base_indent < 0:
            base_indent = indent
        value, ok = _scalar(rest)
        if not ok:
            continue
        if indent == base_indent:
            variables[key] = value
        else:
            scoped.setdefault(key, value)
    return name, {**scoped, **variables}, macro_paths


def load_project(root: Path) -> Project:
    yml = root / "dbt_project.yml"
    text = _read(yml) or ""
    name, variables, macro_paths = read_project_yaml(text)
    files: list[Path] = []
    for rel in macro_paths:
        folder = (root / rel).resolve()
        if not folder.is_dir() or not _inside(folder, root):
            continue
        for path in sorted(folder.rglob("*.sql")):
            if path.is_file():
                files.append(path)
            if len(files) >= MAX_MACRO_FILES:
                break
    stamp_parts = []
    for path in [yml, *files]:
        try:
            st = path.stat()
            stamp_parts.append((str(path), st.st_mtime_ns, st.st_size))
        except OSError:
            stamp_parts.append((str(path), 0, 0))
    stamp = tuple(stamp_parts)
    cached = _CACHE.get(str(root))
    if cached and cached[0] == stamp:
        return cached[1]
    project = Project(root=root, name=name, variables=variables)
    for path in files:
        source = _read(path)
        if source:
            for macro_name, macro in jinja_lite.collect_macros(source).items():
                project.macros.setdefault(macro_name, macro)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[str(root)] = (stamp, project)
    return project


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def project_for(path: str | os.PathLike[str] | None) -> Project | None:
    if path is None:
        return None
    root = find_root(path)
    return load_project(root) if root is not None else None


def render_model(source: str, model_name: str = "this", path: str | os.PathLike[str] | None = None,
                 dialect: str | None = None) -> jinja_lite.Result | None:
    """Render with the sandboxed renderer, or None when the model uses Jinja outside the safe subset."""
    try:
        project = project_for(path)
    except OSError:
        project = None
    target = {"type": dialect} if dialect else None
    try:
        return jinja_lite.render(source, model_name, project.macros if project else None,
                                 project.variables if project else None, target)
    except jinja_lite.Unsupported:
        return None
    except RecursionError:
        return None


def compiled_twin(compiled_dir: str | os.PathLike[str], file: str | os.PathLike[str]) -> Path | None:
    """The compiled SQL dbt wrote for `file`: `<compiled>/<project>/<path inside the project>` (or the same tail
    directly under the folder). None when there is none. Never leaves `compiled_dir`."""
    base = Path(compiled_dir)
    if not base.is_dir():
        return None
    source = Path(file).resolve()
    tails: list[Path] = []
    root = find_root(source)
    if root is not None:
        try:
            tails.append(source.relative_to(root))
        except ValueError:
            pass
    parts = source.parts
    for keep in range(min(len(parts) - 1, 6), 0, -1):
        tail = Path(*parts[-keep:])
        if tail not in tails:
            tails.append(tail)
    try:
        subdirs = sorted(p for p in base.iterdir() if p.is_dir())[:50]
    except OSError:
        subdirs = []
    for tail in tails:
        for folder in [*subdirs, base]:
            candidate = folder / tail
            if candidate.is_file() and _inside(candidate, base):
                return candidate
    return None


def read_compiled(compiled_dir: str | os.PathLike[str] | None, file: str | os.PathLike[str]) -> str | None:
    if not compiled_dir:
        return None
    twin = compiled_twin(compiled_dir, file)
    if twin is None:
        return None
    from .security import secret_file_reason

    if secret_file_reason(twin):   # a link to gulliver.toml or a key file is not a compiled model
        return None
    return _read(twin)


def check_compiled_dir(compiled_dir: str | os.PathLike[str] | None) -> None:
    if compiled_dir and not Path(compiled_dir).is_dir():
        raise ValueError(f"--compiled {compiled_dir} is not a folder. Give dbt's compiled folder, for example "
                         "target/compiled (run `dbt compile` first).")
