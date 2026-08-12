#!/usr/bin/env python3
"""Scan a Vue/Spark frontend project into WikiLab machine-readable facts.

This script is deterministic and dependency-free. It does not run npm, build
the project, install packages, or modify source files.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from wikibuild_common import (
    DEFAULT_MAX_FILE_SIZE_BYTES,
    DEFAULT_MAX_RUNTIME_SECONDS,
    ScanRunGuard,
    add_location_manifest,
    add_location_metadata,
    make_registry_record,
    resolve_project_config,
    resolve_wiki_destination,
    safe_file_digest,
    save_default_wiki_root,
    update_wiki_registry,
    write_project_pointer,
)


SOURCE_SUFFIXES = (".vue", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
ROOT_CONFIG_FILES = (
    "package.json",
    "vue.config.js",
    "spark.config.js",
    "babel.config.js",
    "postcss.config.js",
    "tsconfig.json",
    "jsconfig.json",
)
IGNORE_DIRS = {
    ".git",
    ".idea",
    ".vscode",
    "node_modules",
    "dist",
    "build",
    "coverage",
    "lib",
    ".cache",
    ".output",
    ".nuxt",
    ".next",
}
MODULE_DOC_DIR = "wiki/modules"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", help="Frontend project root containing package.json.")
    parser.add_argument("--wiki-dir", help="Wiki output directory.")
    parser.add_argument(
        "--wiki-root",
        help="WikiLab root directory. The project Wiki is written to <wiki-root>/<project-name> unless --wiki-dir is set.",
    )
    parser.add_argument("--project-name", help="Wiki project name. Defaults to package name or root folder.")
    parser.add_argument("--project-config", help="JSON config with local project mappings.")
    parser.add_argument("--project", help="Project key inside --project-config.")
    parser.add_argument(
        "--save-wiki-root",
        action="store_true",
        help="Save the resolved WikiLab root to ~/.wikibuild/config.json for future scans.",
    )
    parser.add_argument(
        "--write-project-pointer",
        action="store_true",
        help="Write .wikibuild.json in the project root. Use only after explicit user approval.",
    )
    parser.add_argument(
        "--mode",
        choices=("full", "changed-only"),
        default="full",
        help="Scan all groups or mark changed groups since previous scan.",
    )
    parser.add_argument(
        "--max-candidates",
        type=int,
        default=20,
        help="Maximum candidate components recorded per module.",
    )
    parser.add_argument(
        "--max-leaf-components",
        type=int,
        default=30,
        help="Split module documentation tasks into component groups above this size.",
    )
    parser.add_argument(
        "--max-runtime-seconds",
        type=int,
        default=DEFAULT_MAX_RUNTIME_SECONDS,
        help="Abort the scan after this many wall-clock seconds. Use 0 to disable.",
    )
    parser.add_argument(
        "--stale-lock-seconds",
        type=int,
        help="Treat an existing scan lock older than this many seconds as stale.",
    )
    parser.add_argument(
        "--max-file-size-bytes",
        type=int,
        default=DEFAULT_MAX_FILE_SIZE_BYTES,
        help="Skip source files larger than this many bytes. Use 0 to disable.",
    )
    parser.add_argument("--print-summary", action="store_true")
    args = parser.parse_args()

    config_entry = resolve_project_config(args.project_config, args.project)
    root = Path(args.root or config_entry.get("root", ".")).resolve()
    if not (root / "package.json").exists():
        raise SystemExit(f"package.json not found: {root / 'package.json'}")

    package_info = read_package(root / "package.json")
    project_name = args.project_name or config_entry.get("wiki_project") or config_entry.get("project_name") or package_info.get("name") or root.name
    destination = resolve_wiki_destination(
        root=root,
        project_name=project_name,
        explicit_wiki_dir=args.wiki_dir,
        explicit_wiki_root=args.wiki_root,
        config_wiki_dir=config_entry.get("wiki_dir"),
        config_wiki_root=config_entry.get("wiki_root"),
    )
    wiki_dir = destination.wiki_dir
    wiki_root = destination.wiki_root
    sources_dir = wiki_dir / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)
    saved_config_path = save_default_wiki_root(wiki_root, config_path=destination.config_path) if args.save_wiki_root else None
    planned_registry_path = wiki_root / "_registry.json"
    guard = ScanRunGuard(
        wiki_dir=wiki_dir,
        scanner_name="scan_frontend_project",
        project_name=project_name,
        project_type="frontend",
        root=root,
        max_runtime_seconds=args.max_runtime_seconds,
        stale_lock_seconds=args.stale_lock_seconds,
    ).start()
    guard.progress("configured", wiki_root=str(wiki_root), mode=args.mode)

    previous_hashes_path = sources_dir / "file-hashes.json"
    previous_hashes = read_json(previous_hashes_path).get("files", {})

    guard.check_timeout("collect-frontend-files")
    files = collect_frontend_files(root, guard=guard)
    guard.progress("frontend-files-collected", file_count=len(files))
    facts = []
    for path in files:
        guard.check_timeout("scan-frontend-file", file=to_posix(path.relative_to(root)))
        fact = scan_frontend_file(root, path, args.max_file_size_bytes)
        if fact:
            facts.append(fact)
    facts = [fact for fact in facts if fact]
    modules = build_modules(project_name, facts, package_info, args.max_candidates)

    current_hashes: dict[str, str] = {}
    changed_paths: set[str] = set()
    for path in files:
        guard.check_timeout("hash-frontend-file", file=to_posix(path.relative_to(root)))
        rel = to_posix(path.relative_to(root))
        digest = sha256_file(path, args.max_file_size_bytes)
        current_hashes[rel] = digest
        if previous_hashes.get(rel) != digest:
            changed_paths.add(rel)

    changed_modules: list[str] = []
    for module in modules:
        module_changed = args.mode == "full" or any(path in changed_paths for path in module["source_files"])
        module["changed"] = module_changed
        if module_changed:
            changed_modules.append(module["name"])
    guard.progress("frontend-files-scanned", component_count=len(facts), changed_path_count=len(changed_paths))

    guard.check_timeout("build-indexes")
    generated_at = now_iso()
    scan = {
        "schema_version": 1,
        "generated_at": generated_at,
        "mode": args.mode,
        "project": {
            "type": "frontend",
            "root": str(root),
            "wiki_dir": str(wiki_dir),
            "wiki_root": str(wiki_root),
            "name": project_name,
            "package_name": package_info.get("name"),
            "version": package_info.get("version"),
            "framework_hints": detect_frameworks(package_info),
            "module_count": len(modules),
            "component_count": len(facts),
        },
        "changed_modules": changed_modules,
        "changed_paths": sorted(changed_paths),
        "modules": modules,
    }

    component_index = build_component_index(project_name, generated_at, modules)
    api_index = build_api_index(project_name, generated_at, modules)
    route_index = build_route_index(project_name, generated_at, modules)
    module_tree = build_module_tree(project_name, generated_at, modules, args.max_leaf_components)
    doc_plan = build_doc_plan(project_name, root, wiki_dir, modules, module_tree, generated_at)
    metadata = build_metadata(
        root=root,
        wiki_dir=wiki_dir,
        package_info=package_info,
        modules=modules,
        generated_at=generated_at,
        mode=args.mode,
        changed_modules=changed_modules,
        max_candidates=args.max_candidates,
        max_leaf_components=args.max_leaf_components,
        config_entry=config_entry,
    )
    add_location_metadata(
        metadata,
        destination=destination,
        registry_path=planned_registry_path,
        saved_config_path=saved_config_path,
    )
    metadata["safety"] = {
        "max_runtime_seconds": args.max_runtime_seconds,
        "stale_lock_seconds": guard.stale_lock_seconds,
        "max_file_size_bytes": args.max_file_size_bytes,
        "lock_path": str(guard.lock_path),
        "progress_log": str(guard.progress_path),
    }

    module_map = {
        "schema_version": 1,
        "project": project_name,
        "project_type": "frontend",
        "generated_at": generated_at,
        "modules": {
            module["name"]: {
                "path": module["path"],
                "wiki_page": module["wiki_page"],
                "doc_task_id": module_doc_task_id(module["name"]),
                "role": module["role"],
                "component_count": module["component_count"],
                "route_paths": module["route_paths"],
                "api_paths": module["api_paths"],
                "external_imports": module["external_imports"],
                "candidate_components": [
                    {
                        "component_id": item["component_id"],
                        "name": item["name"],
                        "role": item["role"],
                        "path": item["path"],
                    }
                    for item in module["candidate_components"]
                ],
                "component_groups": module_tree["module_groups"].get(module["name"], []),
                "changed": module["changed"],
            }
            for module in modules
        },
    }

    manifest = {
        "schema_version": 1,
        "project": project_name,
        "project_type": "frontend",
        "generated_at": generated_at,
        "root": str(root),
        "wiki_dir": str(wiki_dir),
        "wiki_root": str(wiki_root),
        "wiki_location_source": destination.source,
        "wiki_registry": str(planned_registry_path),
        "entrypoint": "index.md",
        "machine_indexes": {
            "module_map": "module-map.json",
            "module_tree": "module-tree.json",
            "component_index": "component-index.json",
            "api_index": "api-index.json",
            "route_index": "route-index.json",
            "doc_plan": "doc-plan.json",
            "metadata": "metadata.json",
            "raw_scan": "sources/project-scan.json",
            "file_hashes": "sources/file-hashes.json",
        },
        "recommended_read_order": [
            "manifest.json",
            "module-map.json",
            "route-index.json when locating pages or navigation",
            "api-index.json when locating backend calls",
            "component-index.json when locating components, stores, or services",
            "doc-plan.json when delegating Wiki work",
            "index.md",
            "only relevant module pages",
            "source files only when Wiki evidence is insufficient",
        ],
        "changed_modules": changed_modules,
        "modules": [
            {
                "name": module["name"],
                "path": module["path"],
                "wiki_page": module["wiki_page"],
                "doc_task_id": module_doc_task_id(module["name"]),
                "role": module["role"],
                "changed": module["changed"],
                "route_path_count": len(module["route_paths"]),
                "api_path_count": len(module["api_paths"]),
                "candidate_component_count": len(module["candidate_components"]),
                "component_count": module["component_count"],
            }
            for module in modules
        ],
    }
    add_location_manifest(manifest, destination=destination, registry_path=planned_registry_path)

    write_json(sources_dir / "project-scan.json", scan)
    write_json(wiki_dir / "module-map.json", module_map)
    write_json(wiki_dir / "module-tree.json", module_tree)
    write_json(wiki_dir / "component-index.json", component_index)
    write_json(wiki_dir / "api-index.json", api_index)
    write_json(wiki_dir / "route-index.json", route_index)
    write_json(wiki_dir / "doc-plan.json", doc_plan)
    write_json(wiki_dir / "metadata.json", metadata)
    write_json(wiki_dir / "manifest.json", manifest)
    write_json(
        previous_hashes_path,
        {
            "schema_version": 1,
            "generated_at": generated_at,
            "root": str(root),
            "files": current_hashes,
        },
    )
    write_markdown_scaffold(wiki_dir, root, project_name, manifest, modules, route_index, api_index, metadata, args.mode)
    guard.check_timeout("update-registry")
    registry_path = update_wiki_registry(
        wiki_root,
        make_registry_record(
            project_name=project_name,
            project_type="frontend",
            root=root,
            wiki_dir=wiki_dir,
            generated_at=generated_at,
            mode=args.mode,
            module_count=len(modules),
            component_count=len(facts),
            route_count=route_index["route_count"],
            api_path_count=api_index["api_path_count"],
        ),
    )
    pointer_path = (
        write_project_pointer(
            root=root,
            project_name=project_name,
            project_type="frontend",
            wiki_dir=wiki_dir,
            registry_path=registry_path,
        )
        if args.write_project_pointer
        else None
    )
    guard.close(
        "completed",
        module_count=len(modules),
        component_count=len(facts),
        route_count=route_index["route_count"],
        api_path_count=api_index["api_path_count"],
        changed_module_count=len(changed_modules),
    )

    if args.print_summary:
        print(
            json.dumps(
                {
                    "project": project_name,
                    "root": str(root),
                    "wiki_dir": str(wiki_dir),
                    "wiki_root": str(wiki_root),
                    "wiki_location_source": destination.source,
                    "wiki_registry": str(registry_path),
                    "progress_log": str(guard.progress_path),
                    "project_pointer": str(pointer_path) if pointer_path else None,
                    "module_count": len(modules),
                    "component_count": len(facts),
                    "route_count": route_index["route_count"],
                    "api_path_count": api_index["api_path_count"],
                    "changed_modules": changed_modules,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


def read_package(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}


def collect_frontend_files(root: Path, guard: ScanRunGuard | None = None) -> list[Path]:
    selected: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        if guard is not None:
            guard.check_timeout("walk-frontend-files", directory=str(Path(dirpath)))
        current = Path(dirpath)
        dirnames[:] = [name for name in dirnames if name not in IGNORE_DIRS and not name.startswith(".git")]
        for filename in filenames:
            path = current / filename
            rel_parts = path.relative_to(root).parts
            if any(part in IGNORE_DIRS for part in rel_parts):
                continue
            if filename in ROOT_CONFIG_FILES or path.suffix.lower() in SOURCE_SUFFIXES:
                selected.append(path)
    return sorted(set(selected), key=lambda item: to_posix(item.relative_to(root)))


def scan_frontend_file(root: Path, path: Path, max_file_size_bytes: int) -> dict[str, Any] | None:
    rel = to_posix(path.relative_to(root))
    try:
        if path.name.startswith(".env"):
            text = ""
        elif max_file_size_bytes > 0 and path.stat().st_size > max_file_size_bytes:
            text = ""
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    role = classify_role(rel, path, text)
    name = extract_display_name(path, text)
    route_paths = extract_route_paths(text) if text else []
    api_paths = extract_api_paths(rel, text, role) if text else []
    imports = extract_imports(text) if text else []
    external_imports = sorted({package_name(value) for value in imports if package_name(value)})
    module_name, module_role = classify_module(rel, role)
    score = score_component(rel, role, route_paths, api_paths, imports)
    component = {
        "component_id": make_component_id(module_name, rel, name),
        "name": name,
        "module": module_name,
        "module_role": module_role,
        "role": role,
        "path": rel,
        "suffix": path.suffix.lower(),
        "route_paths": route_paths,
        "api_paths": api_paths,
        "imports": imports[:80],
        "external_imports": external_imports,
        "score": score,
    }
    return component


def classify_role(rel: str, path: Path, text: str) -> str:
    lowered = rel.lower()
    name = path.name.lower()
    if name in {"package.json", "vue.config.js", "spark.config.js", "babel.config.js", "postcss.config.js", "tsconfig.json", "jsconfig.json"}:
        return "Config"
    if re.search(r"(^|/)(main|app|bootstrap|plugin|index)\.(js|ts|vue)$", lowered):
        return "Entry"
    if "/router" in lowered or "router/" in lowered or re.search(r"\bpath\s*:", text):
        return "Route"
    if is_api_like(rel, text):
        return "ApiService"
    if "/store" in lowered or "/stores" in lowered or "vuex" in text or "pinia" in text:
        return "Store"
    if path.suffix.lower() == ".vue" and ("/views/" in lowered or "/pages/" in lowered):
        return "Page"
    if path.suffix.lower() == ".vue":
        return "Component"
    if "/components/" in lowered:
        return "Component"
    if "/utils/" in lowered or "/common/" in lowered or "/helpers/" in lowered:
        return "Util"
    if "/directive" in lowered or "/mixins/" in lowered or "/plugins/" in lowered:
        return "Shared"
    return "Source"


def classify_module(rel: str, role: str) -> tuple[str, str]:
    parts = rel.split("/")
    lowered = rel.lower()
    if role in {"Entry", "Config"}:
        return ("entry-config", "EntryConfig")
    if role == "Route":
        return ("routes", "Route")
    if role == "ApiService":
        return ("api-services", "Api")
    if role == "Store":
        return ("state", "State")
    for anchor, label in (("views", "Page"), ("pages", "Page"), ("modules", "Page"), ("business", "Page")):
        if anchor in parts:
            idx = parts.index(anchor)
            segment = parts[idx + 1] if idx + 1 < len(parts) else anchor
            return (f"page:{segment}", label)
    if "src/components/" in lowered:
        segment = parts[parts.index("components") + 1] if "components" in parts and parts.index("components") + 1 < len(parts) else "shared"
        return (f"component:{segment}", "Component")
    if "src/" in lowered:
        return ("shared-src", "Shared")
    return ("project-root", "Root")


def is_api_like(rel: str, text: str) -> bool:
    lowered = rel.lower()
    if any(part in lowered for part in ("/api/", "/apis/", "/service/", "/services/", "/request", "/http")):
        return True
    return bool(re.search(r"\b(axios|fetch|request|get|post|put|delete|patch)\s*\(", text))


def extract_display_name(path: Path, text: str) -> str:
    match = re.search(r"\bname\s*:\s*['\"]([^'\"]+)['\"]", text)
    if match:
        return match.group(1)
    match = re.search(r"\b(?:export\s+default\s+)?(?:class|function)\s+([A-Za-z_$][\w$]*)", text)
    if match:
        return match.group(1)
    return path.stem


def extract_route_paths(text: str) -> list[str]:
    values = re.findall(r"\bpath\s*:\s*['\"]([^'\"]+)['\"]", text)
    return sorted({value for value in values if value})


def extract_api_paths(rel: str, text: str, role: str) -> list[str]:
    if role not in {"ApiService", "Page", "Component", "Store", "Route", "Source"} and not is_api_like(rel, text):
        return []
    values = re.findall(r"['\"]((?:https?://|/api/|/[A-Za-z0-9][A-Za-z0-9_./${}:?=&%-]*))[\"']", text)
    cleaned = []
    for value in values:
        if value.startswith("//"):
            continue
        if len(value) > 180:
            continue
        if value in {"/", "/#", "/src", "/assets"}:
            continue
        cleaned.append(value)
    return sorted(set(cleaned))


def extract_imports(text: str) -> list[str]:
    imports = []
    patterns = [
        r"\bimport\s+(?:[^'\"]+\s+from\s+)?['\"]([^'\"]+)['\"]",
        r"\brequire\s*\(\s*['\"]([^'\"]+)['\"]\s*\)",
        r"\bimport\s*\(\s*['\"]([^'\"]+)['\"]\s*\)",
    ]
    for pattern in patterns:
        imports.extend(re.findall(pattern, text))
    return sorted(set(imports))


def package_name(value: str) -> str:
    if value.startswith((".", "/", "@/")):
        return ""
    if value.startswith("@"):
        parts = value.split("/")
        return "/".join(parts[:2]) if len(parts) >= 2 else value
    return value.split("/", 1)[0]


def score_component(rel: str, role: str, routes: list[str], apis: list[str], imports: list[str]) -> int:
    score = 0
    role_scores = {
        "Entry": 90,
        "Route": 80,
        "Page": 70,
        "ApiService": 65,
        "Store": 60,
        "Component": 35,
        "Config": 30,
        "Util": 25,
        "Shared": 20,
        "Source": 10,
    }
    score += role_scores.get(role, 10)
    score += min(len(routes), 10) * 3
    score += min(len(apis), 10) * 3
    score += min(len(imports), 20)
    if "/src/" in f"/{rel}":
        score += 5
    return score


def build_modules(
    project_name: str,
    facts: list[dict[str, Any]],
    package_info: dict[str, Any],
    max_candidates: int,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        grouped.setdefault(fact["module"], []).append(fact)

    modules: list[dict[str, Any]] = []
    package_deps = sorted(set(package_info.get("dependencies", {})) | set(package_info.get("devDependencies", {})))
    for module_name, members in sorted(grouped.items()):
        members = sorted(members, key=lambda item: (-item["score"], item["path"]))
        source_files = sorted({item["path"] for item in members})
        route_paths = sorted({path for item in members for path in item["route_paths"]})
        api_paths = sorted({path for item in members for path in item["api_paths"]})
        external_imports = sorted({dep for item in members for dep in item["external_imports"]})
        role = module_role_from_members(members)
        modules.append(
            {
                "name": module_name,
                "path": common_module_path(source_files),
                "role": role,
                "wiki_page": f"{MODULE_DOC_DIR}/{safe_page_name(module_name)}.md",
                "component_count": len(members),
                "components": [{key: value for key, value in item.items() if key != "score"} for item in sorted(members, key=lambda item: item["path"])],
                "candidate_components": [
                    {key: value for key, value in item.items() if key != "score"}
                    for item in members[:max_candidates]
                ],
                "route_paths": route_paths,
                "api_paths": api_paths,
                "external_imports": external_imports,
                "package_dependencies": [dep for dep in package_deps if dep in external_imports],
                "source_files": source_files,
                "changed": False,
            }
        )
    return modules


def module_role_from_members(members: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for item in members:
        counts[item["module_role"]] = counts.get(item["module_role"], 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def common_module_path(paths: list[str]) -> str:
    if not paths:
        return ""
    if len(paths) == 1:
        return str(Path(paths[0]).parent).replace("\\", "/")
    common = os.path.commonpath([path.replace("/", os.sep) for path in paths])
    return common.replace("\\", "/")


def build_component_index(project_name: str, generated_at: str, modules: list[dict[str, Any]]) -> dict[str, Any]:
    components: dict[str, dict[str, Any]] = {}
    by_module: dict[str, list[str]] = {}
    by_role: dict[str, list[str]] = {}
    for module in modules:
        ids = []
        for component in module["components"]:
            component_id = component["component_id"]
            components[component_id] = {
                **component,
                "module": module["name"],
                "module_role": module["role"],
                "module_wiki_page": module["wiki_page"],
            }
            ids.append(component_id)
            by_role.setdefault(component["role"], []).append(component_id)
        by_module[module["name"]] = sorted(ids)
    return {
        "schema_version": 1,
        "project": project_name,
        "project_type": "frontend",
        "generated_at": generated_at,
        "component_count": len(components),
        "components": dict(sorted(components.items())),
        "by_module": dict(sorted(by_module.items())),
        "by_role": {role: sorted(ids) for role, ids in sorted(by_role.items())},
    }


def build_api_index(project_name: str, generated_at: str, modules: list[dict[str, Any]]) -> dict[str, Any]:
    entries = []
    by_path: dict[str, list[dict[str, str]]] = {}
    for module in modules:
        for component in module["components"]:
            for api_path in component["api_paths"]:
                entry = {
                    "path": api_path,
                    "module": module["name"],
                    "component_id": component["component_id"],
                    "component_name": component["name"],
                    "source": component["path"],
                    "module_wiki_page": module["wiki_page"],
                }
                entries.append(entry)
                by_path.setdefault(api_path, []).append(
                    {
                        "module": module["name"],
                        "component_id": component["component_id"],
                        "source": component["path"],
                    }
                )
    entries.sort(key=lambda item: (item["path"], item["module"], item["source"]))
    return {
        "schema_version": 1,
        "project": project_name,
        "project_type": "frontend",
        "generated_at": generated_at,
        "api_path_count": len(entries),
        "api_paths": entries,
        "by_path": {path: sorted(values, key=lambda item: (item["module"], item["source"])) for path, values in sorted(by_path.items())},
    }


def build_route_index(project_name: str, generated_at: str, modules: list[dict[str, Any]]) -> dict[str, Any]:
    entries = []
    by_path: dict[str, list[dict[str, str]]] = {}
    for module in modules:
        for component in module["components"]:
            for route_path in component["route_paths"]:
                entry = {
                    "path": route_path,
                    "module": module["name"],
                    "component_id": component["component_id"],
                    "component_name": component["name"],
                    "source": component["path"],
                    "module_wiki_page": module["wiki_page"],
                }
                entries.append(entry)
                by_path.setdefault(route_path, []).append(
                    {
                        "module": module["name"],
                        "component_id": component["component_id"],
                        "source": component["path"],
                    }
                )
    entries.sort(key=lambda item: (item["path"], item["module"], item["source"]))
    return {
        "schema_version": 1,
        "project": project_name,
        "project_type": "frontend",
        "generated_at": generated_at,
        "route_count": len(entries),
        "routes": entries,
        "by_path": {path: sorted(values, key=lambda item: (item["module"], item["source"])) for path, values in sorted(by_path.items())},
    }


def build_module_tree(
    project_name: str,
    generated_at: str,
    modules: list[dict[str, Any]],
    max_leaf_components: int,
) -> dict[str, Any]:
    children = []
    processing_order = []
    module_groups: dict[str, list[dict[str, Any]]] = {}
    for module in modules:
        groups = split_component_groups(module, max_leaf_components)
        module_groups[module["name"]] = groups
        group_nodes = [
            {
                "id": group["id"],
                "type": "component-group",
                "name": group["name"],
                "module": module["name"],
                "component_count": group["component_count"],
                "components": group["components"],
            }
            for group in groups
        ]
        processing_order.extend(group["id"] for group in groups)
        node = {
            "id": module_tree_node_id(module["name"]),
            "type": "frontend-module",
            "name": module["name"],
            "role": module["role"],
            "path": module["path"],
            "wiki_page": module["wiki_page"],
            "component_count": module["component_count"],
            "candidate_components": [item["component_id"] for item in module["candidate_components"]],
            "components": [] if group_nodes else [item["component_id"] for item in module["components"]],
            "children": group_nodes,
        }
        children.append(node)
        processing_order.append(node["id"])
    root_node = {"id": f"project:{safe_id(project_name)}", "type": "frontend-project", "name": project_name, "children": children}
    processing_order.append(root_node["id"])
    return {
        "schema_version": 1,
        "project": project_name,
        "project_type": "frontend",
        "generated_at": generated_at,
        "strategy": "leaf component groups -> frontend module rollups -> project overview",
        "max_leaf_components": max_leaf_components,
        "tree": root_node,
        "processing_order": processing_order,
        "module_groups": module_groups,
    }


def build_doc_plan(
    project_name: str,
    root: Path,
    wiki_dir: Path,
    modules: list[dict[str, Any]],
    module_tree: dict[str, Any],
    generated_at: str,
) -> dict[str, Any]:
    tasks = []
    processing_order = []
    module_task_ids = []
    machine_indexes = [
        "manifest.json",
        "module-map.json",
        "module-tree.json",
        "component-index.json",
        "api-index.json",
        "route-index.json",
        "sources/project-scan.json",
    ]
    for module in modules:
        depends_on = []
        group_pages = []
        for group in module_tree["module_groups"].get(module["name"], []):
            task_id = group_doc_task_id(module["name"], group["name"])
            page = f"{MODULE_DOC_DIR}/{safe_page_name(module['name'])}-{safe_page_name(group['name'])}.md"
            group_pages.append(page)
            tasks.append(
                make_doc_task(
                    task_id=task_id,
                    kind="frontend-component-group-doc",
                    title=f"{module['name']} {group['name']}",
                    depends_on=[],
                    inputs={
                        "module": module["name"],
                        "component_ids": group["components"],
                        "source_evidence": group["source_files"],
                        "machine_indexes": machine_indexes,
                    },
                    outputs={"wiki_page": page},
                    allowed_writes=[page, "log.md"],
                    executor_role="frontend-component-documenter",
                )
            )
            depends_on.append(task_id)
            processing_order.append(task_id)

        task_id = module_doc_task_id(module["name"])
        module_task_ids.append(task_id)
        tasks.append(
            make_doc_task(
                task_id=task_id,
                kind="frontend-module-rollup-doc" if depends_on else "frontend-module-doc",
                title=module["name"],
                depends_on=depends_on,
                inputs={
                    "module": module["name"],
                    "component_ids": [item["component_id"] for item in module["components"]],
                    "candidate_component_ids": [item["component_id"] for item in module["candidate_components"]],
                    "source_evidence": top_source_files(module),
                    "group_pages": group_pages,
                    "route_paths": module["route_paths"],
                    "api_paths": module["api_paths"],
                    "machine_indexes": machine_indexes,
                },
                outputs={"wiki_page": module["wiki_page"]},
                allowed_writes=[module["wiki_page"], "log.md"],
                executor_role="frontend-module-documenter",
            )
        )
        processing_order.append(task_id)

    overview_specs = [
        ("doc:overview", "frontend-project-overview-doc", "Project Overview", "wiki/overview/项目总览.md", module_task_ids),
        ("doc:architecture", "frontend-architecture-doc", "Architecture Overview", "wiki/architecture/架构总览.md", module_task_ids),
        ("doc:concepts", "frontend-concept-glossary-doc", "Core Concepts", "wiki/concepts/核心概念.md", module_task_ids),
    ]
    for task_id, kind, title, page, depends_on in overview_specs:
        tasks.append(
            make_doc_task(
                task_id=task_id,
                kind=kind,
                title=title,
                depends_on=depends_on,
                inputs={
                    "module_task_ids": module_task_ids,
                    "machine_indexes": machine_indexes,
                    "module_pages": [module["wiki_page"] for module in modules],
                },
                outputs={"wiki_page": page},
                allowed_writes=[page, "log.md"],
                executor_role="frontend-project-documenter",
            )
        )
        processing_order.append(task_id)
    tasks.append(
        make_doc_task(
            task_id="doc:index",
            kind="wiki-index",
            title="Wiki Index",
            depends_on=["doc:overview", "doc:architecture", "doc:concepts"],
            inputs={
                "machine_indexes": machine_indexes,
                "overview_pages": [spec[3] for spec in overview_specs],
                "module_pages": [module["wiki_page"] for module in modules],
            },
            outputs={"wiki_page": "index.md"},
            allowed_writes=["index.md", "log.md"],
            executor_role="wiki-indexer",
        )
    )
    processing_order.append("doc:index")
    return {
        "schema_version": 1,
        "project": project_name,
        "project_type": "frontend",
        "generated_at": generated_at,
        "root": str(root),
        "wiki_dir": str(wiki_dir),
        "strategy": "Process leaf tasks first, then frontend module rollups, then project-level pages.",
        "handoff_contract": build_a2a_contract(),
        "processing_order": processing_order,
        "tasks": tasks,
    }


def make_doc_task(
    *,
    task_id: str,
    kind: str,
    title: str,
    depends_on: list[str],
    inputs: dict[str, Any],
    outputs: dict[str, str],
    allowed_writes: list[str],
    executor_role: str,
) -> dict[str, Any]:
    return {
        "id": task_id,
        "kind": kind,
        "title": title,
        "status": "pending",
        "depends_on": depends_on,
        "inputs": inputs,
        "outputs": outputs,
        "allowed_writes": allowed_writes,
        "a2a": {
            "protocol": "wikilab-a2a-v1",
            "executor_role": executor_role,
            "executor_rules": [
                "Read only the listed machine indexes, module pages, and source evidence unless blocked.",
                "Write only allowed_writes.",
                "Return structured completion JSON to the planner.",
            ],
            "completion_schema": {
                "task_id": "string",
                "status": "completed|blocked",
                "written_files": ["string"],
                "evidence_files": ["string"],
                "summary": "string",
                "open_questions": ["string"],
            },
        },
    }


def build_a2a_contract() -> dict[str, Any]:
    return {
        "protocol": "wikilab-a2a-v1",
        "planner": "Codex selects ready task ids from doc-plan.json.",
        "executor": "Claude Code or another cheaper executor receives one task object plus referenced files.",
        "reviewer": "Planner verifies output against evidence before accepting dependent tasks.",
        "task_state": ["pending", "in_progress", "completed", "blocked"],
    }


def split_component_groups(module: dict[str, Any], max_leaf_components: int) -> list[dict[str, Any]]:
    components = sorted(module["components"], key=lambda item: item["path"])
    if len(components) <= max_leaf_components:
        return []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for component in components:
        grouped.setdefault(component["role"], []).append(component)
    if len(grouped) <= 1:
        grouped = {
            f"chunk-{index // max_leaf_components + 1}": components[index : index + max_leaf_components]
            for index in range(0, len(components), max_leaf_components)
        }
    return [make_component_group(module["name"], name, members) for name, members in sorted(grouped.items())]


def make_component_group(module_name: str, name: str, components: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": f"group:{safe_id(module_name)}:{safe_id(name)}",
        "name": name,
        "module": module_name,
        "component_count": len(components),
        "components": [item["component_id"] for item in components],
        "source_files": sorted({item["path"] for item in components}),
    }


def top_source_files(module: dict[str, Any], limit: int = 10) -> list[str]:
    paths = []
    for item in module["candidate_components"]:
        if item["path"] not in paths:
            paths.append(item["path"])
    for item in module["components"]:
        if len(paths) >= limit:
            break
        if item["path"] not in paths:
            paths.append(item["path"])
    return paths[:limit]


def build_metadata(
    *,
    root: Path,
    wiki_dir: Path,
    package_info: dict[str, Any],
    modules: list[dict[str, Any]],
    generated_at: str,
    mode: str,
    changed_modules: list[str],
    max_candidates: int,
    max_leaf_components: int,
    config_entry: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "project": package_info.get("name") or root.name,
        "project_type": "frontend",
        "generated_at": generated_at,
        "generator": {
            "name": "build-wiki.scan_frontend_project",
            "version": 3,
            "capabilities": [
                "package-json-scan",
                "vue-component-scan",
                "scan-lock",
                "runtime-timeout",
                "progress-log",
                "large-file-skip",
                "route-index",
                "api-index",
                "component-index",
                "module-tree",
                "doc-plan",
                "a2a-task-contract",
                "generated-markdown-entrypoints",
            ],
        },
        "mode": mode,
        "root": str(root),
        "wiki_dir": str(wiki_dir),
        "git": collect_git_metadata(root),
        "framework_hints": detect_frameworks(package_info),
        "scripts": package_info.get("scripts", {}),
        "limits": {
            "max_candidates": max_candidates,
            "max_leaf_components": max_leaf_components,
        },
        "config_entry": config_entry,
        "module_count": len(modules),
        "component_count": sum(module["component_count"] for module in modules),
        "changed_modules": changed_modules,
    }


def write_markdown_scaffold(
    wiki_dir: Path,
    root: Path,
    project_name: str,
    manifest: dict[str, Any],
    modules: list[dict[str, Any]],
    route_index: dict[str, Any],
    api_index: dict[str, Any],
    metadata: dict[str, Any],
    mode: str,
) -> None:
    for relative_dir in ("wiki/modules", "wiki/overview", "wiki/architecture", "wiki/concepts", "wiki/decisions"):
        (wiki_dir / relative_dir).mkdir(parents=True, exist_ok=True)

    for module in modules:
        page_path = wiki_dir / module["wiki_page"]
        if mode == "full" or module.get("changed") or not page_path.exists():
            page_path.parent.mkdir(parents=True, exist_ok=True)
            page_path.write_text(render_module_page(module), encoding="utf-8")

    (wiki_dir / "index.md").write_text(render_index_page(project_name, manifest, modules, route_index, api_index), encoding="utf-8")
    (wiki_dir / "SCHEMA.md").write_text(render_schema_page(project_name), encoding="utf-8")
    (wiki_dir / "wiki/overview/项目总览.md").write_text(render_overview_page(project_name, root, modules, route_index, api_index, metadata), encoding="utf-8")
    (wiki_dir / "wiki/architecture/架构总览.md").write_text(render_architecture_page(project_name, modules), encoding="utf-8")
    (wiki_dir / "wiki/concepts/核心概念.md").write_text(render_concepts_page(project_name, modules), encoding="utf-8")
    write_legacy_notice(wiki_dir)
    append_log(wiki_dir, project_name, mode, modules, route_index, api_index, metadata)


def render_module_page(module: dict[str, Any]) -> str:
    candidates = module.get("candidate_components", [])[:16]
    route_paths = module.get("route_paths", [])[:30]
    api_paths = module.get("api_paths", [])[:30]
    external_imports = module.get("external_imports", [])[:30]
    role_counts: dict[str, int] = {}
    for component in module.get("components", []):
        role = component.get("role") or "Source"
        role_counts[role] = role_counts.get(role, 0) + 1

    lines = [
        f"# {module['name']}",
        "",
        "> 这是由 build-wiki 扫描器生成的事实入口页：用于定位页面、组件、API service、store 和证据文件；具体交互和业务规则仍需回到源码复核。",
        "",
        "## 模块定位",
        "",
        f"- 模块角色：{module.get('role', '-')}",
        f"- 目录范围：`{module.get('path') or '.'}`",
        f"- 组件/文件数量：{module.get('component_count', 0)}",
        f"- 路由数量：{len(module.get('route_paths', []))}",
        f"- API 调用数量：{len(module.get('api_paths', []))}",
        "",
        "## 路由入口",
        "",
    ]
    if route_paths:
        for route_path in route_paths:
            lines.append(f"- `{route_path}`")
        if len(module.get("route_paths", [])) > len(route_paths):
            lines.append(f"- 其余 {len(module['route_paths']) - len(route_paths)} 条请查 `route-index.json`。")
    else:
        lines.append("- 该模块未发现路由 path。")

    lines.extend(["", "## API 调用", ""])
    if api_paths:
        for api_path in api_paths:
            lines.append(f"- `{api_path}`")
        if len(module.get("api_paths", [])) > len(api_paths):
            lines.append(f"- 其余 {len(module['api_paths']) - len(api_paths)} 条请查 `api-index.json`。")
    else:
        lines.append("- 该模块未发现 API 字符串；可从组件候选继续查 import 和调用处。")

    lines.extend(["", "## 候选组件/文件", "", "| 名称 | 类型 | 源码 | 路由/API 线索 |", "|------|------|------|------|"])
    if candidates:
        for item in candidates:
            hints = []
            hints.extend(f"`{path}`" for path in item.get("route_paths", [])[:3])
            hints.extend(f"`{path}`" for path in item.get("api_paths", [])[:3])
            lines.append(f"| {item.get('name', '')} | {item.get('role', '')} | `{item.get('path', '')}` | {', '.join(hints) or '-'} |")
    else:
        lines.append("| - | - | - | - |")

    lines.extend(["", "## 组件分布", ""])
    if role_counts:
        for role, count in sorted(role_counts.items(), key=lambda pair: (-pair[1], pair[0])):
            lines.append(f"- {role}: {count}")
    else:
        lines.append("- 暂无组件统计。")

    lines.extend(["", "## 外部依赖线索", ""])
    if external_imports:
        for dep in external_imports:
            lines.append(f"- `{dep}`")
        if len(module.get("external_imports", [])) > len(external_imports):
            lines.append(f"- 其余 {len(module['external_imports']) - len(external_imports)} 项请查 `module-map.json`。")
    else:
        lines.append("- 未发现外部包 import。")

    lines.extend(["", "## 证据来源", ""])
    for source in top_source_files(module, 12):
        lines.append(f"- `{source}`")
    if not top_source_files(module, 12):
        lines.append("- 暂无候选源码。")

    lines.extend(
        [
            "",
            "## 未确认事项",
            "",
            "- 本页不声称完整交互链路；改 UI、状态流或接口参数时仍应读取上方源码并验证页面行为。",
            "",
        ]
    )
    return "\n".join(lines)


def render_index_page(
    project_name: str,
    manifest: dict[str, Any],
    modules: list[dict[str, Any]],
    route_index: dict[str, Any],
    api_index: dict[str, Any],
) -> str:
    lines = [
        f"# {project_name} Wiki",
        "",
        "## 先读什么",
        "",
        "1. `manifest.json`：项目入口、索引位置、模块页路径。",
        "2. `route-index.json`：按菜单、页面 URL、路由 path 定位页面。",
        "3. `api-index.json`：按前端请求路径定位 API service 或调用组件。",
        "4. `component-index.json`：按组件、store、service、源码路径定位文件。",
        "5. 只阅读相关 `wiki/modules/*.md` 和必要源码。",
        "",
        "## 机器索引",
        "",
    ]
    for name, path in manifest.get("machine_indexes", {}).items():
        lines.append(f"- `{name}`: `{path}`")

    lines.extend(
        [
            "",
            "## 当前统计",
            "",
            f"- 模块数：{len(modules)}",
            f"- 路由数：{route_index.get('route_count', 0)}",
            f"- API 调用数：{api_index.get('api_path_count', 0)}",
            f"- 组件/文件数量：{sum(module.get('component_count', 0) for module in modules)}",
            "",
            "## 模块页",
            "",
        ]
    )
    for module in sorted(modules, key=lambda item: item["name"]):
        lines.append(
            f"- [{module['name']}]({module['wiki_page']}): "
            f"{module.get('role', '-')}, {module.get('component_count', 0)} 文件, "
            f"{len(module.get('route_paths', []))} routes, {len(module.get('api_paths', []))} APIs"
        )
    lines.append("")
    return "\n".join(lines)


def render_schema_page(project_name: str) -> str:
    return "\n".join(
        [
            f"# {project_name} WikiLab Schema",
            "",
            "本目录分成机器索引和人类可读页面两层。后续 AI 接需求时，应优先检索 JSON 索引，避免全文读取大型 Markdown 或源码。",
            "",
            "## JSON 索引",
            "",
            "- `manifest.json`：入口清单和推荐读取顺序。",
            "- `module-map.json`：模块到候选组件、路由、API、依赖的映射。",
            "- `route-index.json`：路由 path 到页面/组件源码的映射。",
            "- `api-index.json`：请求路径到 API service 或调用文件的映射。",
            "- `component-index.json`：组件、store、service、util 的文件级事实。",
            "- `module-tree.json`：模块和组件分组，用于拆分 A2A 文档任务。",
            "- `doc-plan.json`：可委托给便宜执行模型的结构化任务合同。",
            "",
            "## Markdown 页面",
            "",
            "- `index.md` 是入口，不应全文读取所有模块页。",
            "- `wiki/modules/*.md` 是事实定位页，不能替代源码验证。",
            "- 旧版目录如 `wiki/组件/` 若存在，只作为历史资料。",
            "",
        ]
    )


def render_overview_page(
    project_name: str,
    root: Path,
    modules: list[dict[str, Any]],
    route_index: dict[str, Any],
    api_index: dict[str, Any],
    metadata: dict[str, Any],
) -> str:
    framework_hints = ", ".join(metadata.get("framework_hints", [])) or "未识别"
    lines = [
        f"# {project_name} 项目总览",
        "",
        "## 项目入口",
        "",
        f"- 源码根目录：`{root}`",
        f"- 技术栈线索：{framework_hints}",
        f"- 模块数：{len(modules)}",
        f"- 路由数：{route_index.get('route_count', 0)}",
        f"- API 调用数：{api_index.get('api_path_count', 0)}",
        "",
        "## 新人阅读路径",
        "",
        "1. 页面需求先查 `route-index.json`，再读对应模块页。",
        "2. 接口联调或后端路径需求先查 `api-index.json`。",
        "3. 组件名、store、工具函数需求先查 `component-index.json`。",
        "4. Wiki 只负责缩小范围，最终修改前仍回到源码确认。",
        "",
        "## 路由较多的模块",
        "",
    ]
    for module in sorted(modules, key=lambda item: len(item.get("route_paths", [])), reverse=True)[:10]:
        lines.append(f"- `{module['name']}`: {len(module.get('route_paths', []))} routes，模块页 `{module['wiki_page']}`")
    lines.extend(["", "## API 较多的模块", ""])
    for module in sorted(modules, key=lambda item: len(item.get("api_paths", [])), reverse=True)[:10]:
        lines.append(f"- `{module['name']}`: {len(module.get('api_paths', []))} APIs，模块页 `{module['wiki_page']}`")
    lines.append("")
    return "\n".join(lines)


def render_architecture_page(project_name: str, modules: list[dict[str, Any]]) -> str:
    role_totals: dict[str, int] = {}
    for module in modules:
        role = module.get("role") or "Source"
        role_totals[role] = role_totals.get(role, 0) + module.get("component_count", 0)

    lines = [
        f"# {project_name} 架构总览",
        "",
        "## 模块扫描视图",
        "",
        "| 模块 | 角色 | 文件数 | 路由数 | API 数 | 目录 |",
        "|------|------|------:|------:|------:|------|",
    ]
    for module in sorted(modules, key=lambda item: item["name"]):
        lines.append(
            f"| `{module['name']}` | {module.get('role', '-')} | {module.get('component_count', 0)} | "
            f"{len(module.get('route_paths', []))} | {len(module.get('api_paths', []))} | `{module.get('path') or '.'}` |"
        )

    lines.extend(["", "## 角色分布", ""])
    for role, count in sorted(role_totals.items(), key=lambda pair: (-pair[1], pair[0])):
        lines.append(f"- {role}: {count}")
    lines.extend(
        [
            "",
            "## 使用边界",
            "",
            "- 当前架构页来自静态扫描，能说明页面、组件、API service、store 和配置入口。",
            "- 它不等同于精确运行时状态流；跨页面交互、缓存和性能问题仍需结合源码和浏览器验证。",
            "",
        ]
    )
    return "\n".join(lines)


def render_concepts_page(project_name: str, modules: list[dict[str, Any]]) -> str:
    lines = [
        f"# {project_name} 核心概念",
        "",
        "| 概念 | 定位方式 |",
        "|------|------|",
        "| Route | 在 `route-index.json` 中按 path 搜索，再读对应模块页和源码。 |",
        "| Page | 通常来自 `src/pages`、`src/views`、`src/modules` 等目录。 |",
        "| Component | 通常来自 `src/components` 或页面内 components 目录。 |",
        "| ApiService | 请求封装或接口调用文件，优先用 `api-index.json` 查。 |",
        "| Store | Vuex/Pinia 或 store 目录中的状态管理文件。 |",
        "",
        "## 页面模块",
        "",
    ]
    for module in sorted([item for item in modules if item.get("role") == "Page"], key=lambda item: item["name"])[:40]:
        lines.append(f"- `{module['name']}`: `{module['wiki_page']}`")
    lines.append("")
    return "\n".join(lines)


def write_legacy_notice(wiki_dir: Path) -> None:
    module_dir = wiki_dir / "wiki/modules"
    for legacy_name in ("组件", "页面", "服务"):
        legacy_dir = wiki_dir / "wiki" / legacy_name
        if legacy_dir.exists() and legacy_dir != module_dir:
            notice = legacy_dir / "README.md"
            notice.write_text(
                "# Legacy Wiki Pages\n\n"
                "这个目录可能来自旧版生成器。新的机器索引以 `manifest.json` 指向的 `wiki/modules/` 为准；"
                "除非你明确要查历史文档，否则不要把这里当作当前入口。\n",
                encoding="utf-8",
            )


def append_log(
    wiki_dir: Path,
    project_name: str,
    mode: str,
    modules: list[dict[str, Any]],
    route_index: dict[str, Any],
    api_index: dict[str, Any],
    metadata: dict[str, Any],
) -> None:
    log_path = wiki_dir / "log.md"
    line = (
        f"- {now_iso()} `{project_name}` {mode}: "
        f"{len(modules)} modules, {sum(module.get('component_count', 0) for module in modules)} components, "
        f"{route_index.get('route_count', 0)} routes, {api_index.get('api_path_count', 0)} API paths, "
        f"generator v{metadata.get('generator', {}).get('version', '')}.\n"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def detect_frameworks(package_info: dict[str, Any]) -> list[str]:
    deps = {**package_info.get("dependencies", {}), **package_info.get("devDependencies", {})}
    hints = []
    if "vue" in deps:
        hints.append(f"Vue {deps['vue']}")
    if "spark" in deps:
        hints.append(f"Spark {deps['spark']}")
    if "vuex" in deps:
        hints.append(f"Vuex {deps['vuex']}")
    if "element-ui" in deps:
        hints.append(f"Element UI {deps['element-ui']}")
    return hints


def module_tree_node_id(module_name: str) -> str:
    return f"module:{safe_id(module_name)}"


def module_doc_task_id(module_name: str) -> str:
    return f"doc:module:{safe_id(module_name)}"


def group_doc_task_id(module_name: str, group_name: str) -> str:
    return f"doc:group:{safe_id(module_name)}:{safe_id(group_name)}"


def make_component_id(module_name: str, rel: str, name: str) -> str:
    return f"component:{safe_id(module_name)}:{rel}#{safe_id(name)}"


def safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.:-]+", "-", value).strip("-") or "item"


def safe_page_name(value: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", value, flags=re.UNICODE).strip("-") or "module"


def collect_git_metadata(root: Path) -> dict[str, Any]:
    commit = run_git(root, ["rev-parse", "HEAD"])
    branch = run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    status = run_git(root, ["status", "--short"])
    return {
        "available": commit is not None,
        "commit": commit,
        "branch": branch,
        "is_dirty": bool(status),
        "status_short": status.splitlines()[:200] if status else [],
    }


def run_git(root: Path, args: list[str]) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def sha256_file(path: Path, max_file_size_bytes: int | None = None) -> str:
    return safe_file_digest(path, max_file_size_bytes)


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return {}


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def to_posix(path: Path) -> str:
    return path.as_posix()


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


if __name__ == "__main__":
    raise SystemExit(main())
