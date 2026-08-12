"""Shared helpers for WikiBuild scanner entrypoints."""

from __future__ import annotations

import datetime as dt
import atexit
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


CONFIG_ENV = "WIKIBUILD_CONFIG"
WIKI_ROOT_ENV = "WIKILAB_HOME"
DEFAULT_MAX_RUNTIME_SECONDS = 3600
DEFAULT_MAX_FILE_SIZE_BYTES = 1_000_000


@dataclass(frozen=True)
class WikiDestination:
    wiki_dir: Path
    wiki_root: Path
    source: str
    config_path: Path


class ScanRunGuard:
    """Own one scan lock and append low-cost progress events."""

    def __init__(
        self,
        *,
        wiki_dir: Path,
        scanner_name: str,
        project_name: str,
        project_type: str,
        root: Path,
        max_runtime_seconds: int = DEFAULT_MAX_RUNTIME_SECONDS,
        stale_lock_seconds: int | None = None,
    ) -> None:
        self.wiki_dir = wiki_dir
        self.scanner_name = scanner_name
        self.project_name = project_name
        self.project_type = project_type
        self.root = root
        self.max_runtime_seconds = max_runtime_seconds
        self.stale_lock_seconds = stale_lock_seconds or max(3600, max_runtime_seconds * 2)
        self.lock_path = wiki_dir / ".wikibuild-scan.lock"
        self.progress_path = wiki_dir / "scan-progress.jsonl"
        self.started_monotonic = time.monotonic()
        self.started_epoch = time.time()
        self.token = f"{os.getpid()}-{uuid.uuid4().hex}"
        self.closed = False

    def start(self) -> "ScanRunGuard":
        self.wiki_dir.mkdir(parents=True, exist_ok=True)
        self._acquire_lock()
        atexit.register(self.close, "process-exit")
        self.progress(
            "started",
            max_runtime_seconds=self.max_runtime_seconds,
            stale_lock_seconds=self.stale_lock_seconds,
        )
        return self

    def check_timeout(self, stage: str, **details: Any) -> None:
        if self.max_runtime_seconds <= 0:
            return
        elapsed = time.monotonic() - self.started_monotonic
        if elapsed <= self.max_runtime_seconds:
            return
        self.progress("timeout", stage=stage, elapsed_seconds=round(elapsed, 3), **details)
        self.close("timeout")
        raise SystemExit(
            f"WikiBuild scan exceeded --max-runtime-seconds={self.max_runtime_seconds} "
            f"at stage {stage!r}; see {self.progress_path}"
        )

    def progress(self, event: str, **details: Any) -> None:
        record = {
            "schema_version": 1,
            "event": event,
            "at": now_iso(),
            "elapsed_seconds": round(time.monotonic() - self.started_monotonic, 3),
            "scanner": self.scanner_name,
            "project": self.project_name,
            "project_type": self.project_type,
            "root": str(self.root),
            "pid": os.getpid(),
        }
        record.update(details)
        append_jsonl(self.progress_path, record)

    def close(self, status: str = "completed", **details: Any) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.progress(status, **details)
        finally:
            self._release_lock()

    def _acquire_lock(self) -> None:
        payload = {
            "schema_version": 1,
            "token": self.token,
            "pid": os.getpid(),
            "scanner": self.scanner_name,
            "project": self.project_name,
            "project_type": self.project_type,
            "root": str(self.root),
            "started_at": now_iso(),
            "started_at_epoch": self.started_epoch,
            "max_runtime_seconds": self.max_runtime_seconds,
            "stale_lock_seconds": self.stale_lock_seconds,
            "progress_log": str(self.progress_path),
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(content)
                return
            except FileExistsError:
                existing = read_json(self.lock_path)
                started = existing.get("started_at_epoch")
                age = time.time() - started if isinstance(started, (int, float)) else None
                if age is not None and age > self.stale_lock_seconds:
                    try:
                        self.lock_path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                raise SystemExit(
                    "Another WikiBuild scan appears to be running for this Wiki directory. "
                    f"Lock: {self.lock_path}; progress: {existing.get('progress_log') or self.progress_path}. "
                    "If the previous scan was killed, remove the lock after confirming no scan is active."
                )

    def _release_lock(self) -> None:
        existing = read_json(self.lock_path)
        if existing.get("token") != self.token:
            return
        try:
            self.lock_path.unlink()
        except FileNotFoundError:
            pass


def resolve_project_config(project_config: str | None, project: str | None) -> dict[str, Any]:
    if not project_config:
        return {}
    config = read_json(Path(project_config))
    projects = config.get("projects", [])
    if not project:
        return {}
    for entry in projects:
        names = {entry.get("name"), entry.get("source_name"), entry.get("wiki_project")}
        if project in names:
            return entry
    raise SystemExit(f"Project {project!r} not found in {project_config}")


def resolve_wiki_destination(
    *,
    root: Path,
    project_name: str,
    explicit_wiki_dir: str | None = None,
    explicit_wiki_root: str | None = None,
    config_wiki_dir: str | None = None,
    config_wiki_root: str | None = None,
) -> WikiDestination:
    config_path = global_config_path()
    global_config = read_json(config_path)

    if explicit_wiki_dir:
        wiki_dir = Path(explicit_wiki_dir).expanduser().resolve()
        return WikiDestination(
            wiki_dir=wiki_dir,
            wiki_root=wiki_dir.parent,
            source="wiki-dir-arg",
            config_path=config_path,
        )

    if explicit_wiki_root:
        wiki_root = Path(explicit_wiki_root).expanduser().resolve()
        return WikiDestination(
            wiki_dir=wiki_root / safe_project_dir(project_name),
            wiki_root=wiki_root,
            source="wiki-root-arg",
            config_path=config_path,
        )

    if config_wiki_dir:
        wiki_dir = Path(config_wiki_dir).expanduser().resolve()
        return WikiDestination(
            wiki_dir=wiki_dir,
            wiki_root=wiki_dir.parent,
            source="project-config-wiki-dir",
            config_path=config_path,
        )

    env_wiki_root = os.environ.get(WIKI_ROOT_ENV)
    global_wiki_root = global_config.get("wiki_root")
    root_value = config_wiki_root or env_wiki_root or global_wiki_root
    if root_value:
        if config_wiki_root:
            source = "project-config-wiki-root"
        elif env_wiki_root:
            source = "wikilab-home-env"
        else:
            source = "global-config-wiki-root"
        wiki_root = Path(root_value).expanduser().resolve()
        return WikiDestination(
            wiki_dir=wiki_root / safe_project_dir(project_name),
            wiki_root=wiki_root,
            source=source,
            config_path=config_path,
        )

    wiki_root = (root.parent / "WikiLab").resolve()
    return WikiDestination(
        wiki_dir=wiki_root / safe_project_dir(project_name),
        wiki_root=wiki_root,
        source="default-parent-wikilab",
        config_path=config_path,
    )


def save_default_wiki_root(wiki_root: Path, *, config_path: Path | None = None) -> Path:
    path = config_path or global_config_path()
    data = read_json(path)
    data.update(
        {
            "schema_version": 1,
            "wiki_root": str(wiki_root.resolve()),
            "updated_at": now_iso(),
        }
    )
    write_json(path, data)
    return path


def make_registry_record(
    *,
    project_name: str,
    project_type: str,
    root: Path,
    wiki_dir: Path,
    generated_at: str,
    mode: str,
    module_count: int,
    component_count: int,
    route_count: int | None = None,
    api_path_count: int | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "project_name": project_name,
        "project_type": project_type,
        "source_root_hash": source_root_hash(root),
        "source_root_hint": str(root.resolve()),
        "wiki_dir": str(wiki_dir.resolve()),
        "manifest": str((wiki_dir / "manifest.json").resolve()),
        "entrypoint": str((wiki_dir / "index.md").resolve()),
        "last_scanned_at": generated_at,
        "last_scan_mode": mode,
        "module_count": module_count,
        "component_count": component_count,
    }
    if route_count is not None:
        record["route_count"] = route_count
    if api_path_count is not None:
        record["api_path_count"] = api_path_count
    return record


def update_wiki_registry(wiki_root: Path, record: dict[str, Any]) -> Path:
    wiki_root.mkdir(parents=True, exist_ok=True)
    registry_path = wiki_root / "_registry.json"
    registry = read_json(registry_path)
    projects = registry.get("projects", [])
    next_projects = []
    replaced = False
    for item in projects:
        if same_project(item, record):
            next_projects.append(record)
            replaced = True
        else:
            next_projects.append(item)
    if not replaced:
        next_projects.append(record)

    next_projects = sorted(
        next_projects,
        key=lambda item: (item.get("project_type", ""), item.get("project_name", "")),
    )
    registry = {
        "schema_version": 1,
        "updated_at": now_iso(),
        "wiki_root": str(wiki_root.resolve()),
        "project_count": len(next_projects),
        "projects": next_projects,
    }
    write_json(registry_path, registry)
    write_wiki_root_index(wiki_root, registry)
    return registry_path


def write_project_pointer(
    *,
    root: Path,
    project_name: str,
    project_type: str,
    wiki_dir: Path,
    registry_path: Path,
) -> Path:
    pointer_path = root / ".wikibuild.json"
    write_json(
        pointer_path,
        {
            "schema_version": 1,
            "project_name": project_name,
            "project_type": project_type,
            "wiki_dir": str(wiki_dir.resolve()),
            "manifest": str((wiki_dir / "manifest.json").resolve()),
            "registry": str(registry_path.resolve()),
            "updated_at": now_iso(),
        },
    )
    return pointer_path


def add_location_metadata(
    metadata: dict[str, Any],
    *,
    destination: WikiDestination,
    registry_path: Path | None = None,
    saved_config_path: Path | None = None,
) -> None:
    metadata["wiki_root"] = str(destination.wiki_root.resolve())
    metadata["wiki_location_source"] = destination.source
    metadata["wikibuild_config"] = str(destination.config_path.resolve())
    if registry_path is not None:
        metadata["wiki_registry"] = str(registry_path.resolve())
    if saved_config_path is not None:
        metadata["saved_wiki_root_config"] = str(saved_config_path.resolve())


def add_location_manifest(
    manifest: dict[str, Any],
    *,
    destination: WikiDestination,
    registry_path: Path | None = None,
) -> None:
    manifest["wiki_root"] = str(destination.wiki_root.resolve())
    manifest["wiki_location_source"] = destination.source
    if registry_path is not None:
        manifest["wiki_registry"] = str(registry_path.resolve())
        manifest["machine_indexes"]["wiki_registry"] = str(registry_path.resolve())


def global_config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".wikibuild" / "config.json"


def safe_project_dir(value: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "-", value, flags=re.UNICODE).strip("-")
    return cleaned or "project"


def source_root_hash(root: Path) -> str:
    normalized = str(root.resolve()).replace("\\", "/").lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def same_project(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left.get("source_root_hash") and left.get("source_root_hash") == right.get("source_root_hash"):
        return True
    return (
        left.get("project_name") == right.get("project_name")
        and left.get("project_type") == right.get("project_type")
    )


def write_wiki_root_index(wiki_root: Path, registry: dict[str, Any]) -> None:
    lines = [
        "# WikiLab Index",
        "",
        "This directory is managed by WikiBuild. Start here when several project Wikis share one root.",
        "",
        "这个目录由 WikiBuild 维护。多个项目共用一个 WikiLab 根目录时，先从这里进入。",
        "",
        "## How To Navigate",
        "",
        "1. Read `_registry.json` to find the target project.",
        "2. Open that project's `manifest.json`.",
        "3. Search machine indexes before reading generated Markdown or source files.",
        "",
        "## 中文导航",
        "",
        "1. 先读 `_registry.json` 找到目标项目。",
        "2. 再打开该项目的 `manifest.json`。",
        "3. 先搜索机器索引，再按需阅读生成文档或源码。",
        "",
        "## Projects",
        "",
        "| Project | Type | Last Scan | Manifest |",
        "| --- | --- | --- | --- |",
    ]
    for item in registry.get("projects", []):
        manifest = item.get("manifest", "")
        try:
            manifest_link = Path(manifest).resolve().relative_to(wiki_root.resolve()).as_posix()
        except (OSError, ValueError):
            manifest_link = manifest
        lines.append(
            f"| {item.get('project_name', '')} | {item.get('project_type', '')} | "
            f"{item.get('last_scanned_at', '')} | `{manifest_link}` |"
        )
    lines.extend(
        [
            "",
            "## Notes",
            "",
            "- Keep this WikiLab root outside business repositories unless explicitly intended.",
            "- Do not commit generated WikiLab output for private projects.",
        ]
    )
    (wiki_root / "index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def append_jsonl(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")


def safe_file_digest(path: Path, max_file_size_bytes: int | None = None) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return "unreadable"
    if max_file_size_bytes and max_file_size_bytes > 0 and size > max_file_size_bytes:
        return f"skipped-large-file:{size}"
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return "unreadable"
    return digest.hexdigest()


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")
