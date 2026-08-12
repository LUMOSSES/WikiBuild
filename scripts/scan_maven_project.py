#!/usr/bin/env python3
"""Scan a Maven multi-module Java project into WikiLab machine-readable facts.

This script is intentionally deterministic and dependency-free. It does not
build the project, execute Maven, or modify source files.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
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


JAVA_SUFFIXES = (".java",)
CORE_NAME_HINTS = (
    "Controller",
    "Service",
    "ServiceImpl",
    "Mapper",
    "Dao",
    "Repository",
    "Client",
    "Feign",
    "Listener",
    "Consumer",
    "Scheduler",
    "Job",
    "Handler",
    "Strategy",
    "Config",
    "Configuration",
    "Entity",
    "PO",
    "DO",
    "DTO",
    "VO",
)
MAPPING_ANNOTATION_RE = re.compile(r"@([A-Za-z_][A-Za-z0-9_]*Mapping)\s*(?:\(([^)]{0,800})\))?")
ROLE_RULES = [
    ("Controller", ("Controller", "RestController")),
    ("Service", ("Service", "ServiceImpl")),
    ("Mapper", ("Mapper", "Dao", "Repository")),
    ("Client", ("FeignClient", "Client", "Feign")),
    ("Listener", ("Listener", "Consumer", "KafkaListener", "RabbitListener")),
    ("Scheduler", ("Scheduled", "Scheduler", "Job")),
    ("Config", ("Configuration", "Config")),
    ("Entity", ("Entity", "Table", "PO", "DO")),
    ("DTO", ("DTO", "VO")),
]
MODULE_DOC_DIR = "wiki/modules"
IGNORE_DIRS = {
    ".git",
    ".idea",
    ".vscode",
    "target",
    "build",
    "out",
    "generated-sources",
    "generated-test-sources",
}


@dataclass
class PomInfo:
    path: Path
    group_id: str
    artifact_id: str
    version: str
    description: str
    modules: list[str]
    properties: dict[str, str]
    dependencies: list[str]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", help="Project root containing pom.xml.")
    parser.add_argument("--project-name", help="Wiki project name. Defaults to root artifactId or root folder.")
    parser.add_argument("--project-config", help="JSON config with local project mappings.")
    parser.add_argument("--project", help="Project key inside --project-config.")
    parser.add_argument(
        "--wiki-dir",
        help="Wiki output directory. Defaults to ../WikiLab/{artifactId}.",
    )
    parser.add_argument(
        "--wiki-root",
        help="WikiLab root directory. The project Wiki is written to <wiki-root>/<project-name> unless --wiki-dir is set.",
    )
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
        help="Scan all modules or mark modules changed since the previous scan.",
    )
    parser.add_argument(
        "--max-candidates",
        type=int,
        default=12,
        help="Maximum core class candidates recorded per module.",
    )
    parser.add_argument(
        "--max-leaf-components",
        type=int,
        default=24,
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
        help="Skip Java source files larger than this many bytes. Use 0 to disable.",
    )
    parser.add_argument("--print-summary", action="store_true")
    args = parser.parse_args()

    config_entry = resolve_project_config(args.project_config, args.project)
    root = Path(args.root or config_entry.get("root", ".")).resolve()
    pom_path = root / "pom.xml"
    if not pom_path.exists():
        raise SystemExit(f"pom.xml not found: {pom_path}")

    root_pom = read_pom(pom_path)
    project_name = args.project_name or config_entry.get("wiki_project") or config_entry.get("project_name") or root_pom.artifact_id or root.name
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
        scanner_name="scan_maven_project",
        project_name=project_name,
        project_type="backend",
        root=root,
        max_runtime_seconds=args.max_runtime_seconds,
        stale_lock_seconds=args.stale_lock_seconds,
    ).start()
    guard.progress("configured", wiki_root=str(wiki_root), mode=args.mode)

    previous_hashes_path = sources_dir / "file-hashes.json"
    previous_hashes = read_json(previous_hashes_path).get("files", {})

    module_specs = []
    all_java_files: list[Path] = []
    for module_name in root_pom.modules:
        guard.check_timeout("collect-module-files", module=module_name)
        module_path = root / module_name
        module_pom = read_pom(module_path / "pom.xml") if (module_path / "pom.xml").exists() else empty_pom(module_path / "pom.xml", module_name)
        java_files = collect_java_files(module_path, guard=guard)
        module_specs.append((module_name, module_path, module_pom, java_files))
        all_java_files.extend(java_files)
        guard.progress("module-files-collected", module=module_name, java_file_count=len(java_files))

    guard.check_timeout("build-string-constant-index", java_file_count=len(all_java_files))
    constant_index = build_string_constant_index(root, all_java_files, args.max_file_size_bytes, guard=guard)
    guard.progress("string-constant-index-built", constant_count=len(constant_index))

    modules = []
    current_hashes: dict[str, str] = {}
    changed_modules: list[str] = []

    for module_name, module_path, module_pom, java_files in module_specs:
        guard.check_timeout("scan-module", module=module_name, java_file_count=len(java_files))
        class_facts = [scan_java_file(root, path, constant_index, args.max_file_size_bytes) for path in java_files]
        class_facts = [fact for fact in class_facts if fact]
        class_facts = [attach_component_id(module_name, fact) for fact in class_facts]
        candidates = select_core_candidates(class_facts, args.max_candidates)

        module_changed = False
        for path in [module_path / "pom.xml", *java_files]:
            if not path.exists() or path.is_dir():
                continue
            rel = to_posix(path.relative_to(root))
            digest = sha256_file(path, args.max_file_size_bytes)
            current_hashes[rel] = digest
            if previous_hashes.get(rel) != digest:
                module_changed = True

        if args.mode == "full":
            module_changed = True
        if module_changed:
            changed_modules.append(module_name)

        modules.append(
            {
                "name": module_name,
                "path": to_posix(module_path.relative_to(root)),
                "artifact_id": module_pom.artifact_id or module_name,
                "description": module_pom.description,
                "pom": to_posix((module_path / "pom.xml").relative_to(root))
                if (module_path / "pom.xml").exists()
                else None,
                "dependencies": module_pom.dependencies,
                "java_file_count": len(java_files),
                "component_count": len(class_facts),
                "components": sorted(
                    [
                        {
                            "component_id": fact["component_id"],
                            "class_name": fact["class_name"],
                            "package": fact["package"],
                            "path": fact["path"],
                            "role": fact["role"],
                            "annotations": fact["annotations"],
                            "methods": fact["methods"],
                            "api_paths": fact["api_paths"],
                        }
                        for fact in class_facts
                    ],
                    key=lambda item: item["component_id"],
                ),
                "candidate_classes": candidates,
                "api_paths": collect_api_paths(class_facts),
                "changed": module_changed,
                "wiki_page": f"wiki/modules/{safe_page_name(module_name)}.md",
            }
        )
        guard.progress(
            "module-scanned",
            module=module_name,
            component_count=len(class_facts),
            api_path_count=len(collect_api_paths(class_facts)),
            changed=module_changed,
        )

    guard.check_timeout("build-indexes")
    scan = {
        "schema_version": 1,
        "generated_at": now_iso(),
        "mode": args.mode,
        "project": {
            "type": "backend",
            "root": str(root),
            "wiki_dir": str(wiki_dir),
            "wiki_root": str(wiki_root),
            "group_id": root_pom.group_id,
            "artifact_id": project_name,
            "version": root_pom.version,
            "description": root_pom.description,
            "properties": root_pom.properties,
            "module_count": len(modules),
        },
        "changed_modules": changed_modules,
        "modules": modules,
    }

    component_index = build_component_index(project_name, scan["generated_at"], modules)
    api_index = build_api_index(project_name, scan["generated_at"], modules)
    module_tree = build_module_tree(project_name, scan["generated_at"], modules, args.max_leaf_components)
    doc_plan = build_doc_plan(project_name, root, wiki_dir, modules, module_tree, scan["generated_at"])
    metadata = build_metadata(
        root=root,
        wiki_dir=wiki_dir,
        root_pom=root_pom,
        modules=modules,
        generated_at=scan["generated_at"],
        mode=args.mode,
        changed_modules=changed_modules,
        max_candidates=args.max_candidates,
        max_leaf_components=args.max_leaf_components,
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
        "project_type": "backend",
        "generated_at": scan["generated_at"],
        "modules": {
            module["name"]: {
                "path": module["path"],
                "wiki_page": module["wiki_page"],
                "doc_task_id": module_doc_task_id(module["name"]),
                "artifact_id": module["artifact_id"],
                "dependencies": module["dependencies"],
                "api_paths": module["api_paths"],
                "component_count": module["component_count"],
                "candidate_classes": [
                    {
                        "component_id": cls["component_id"],
                        "class_name": cls["class_name"],
                        "package": cls["package"],
                        "role": cls["role"],
                        "path": cls["path"],
                    }
                    for cls in module["candidate_classes"]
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
        "project_type": "backend",
        "generated_at": scan["generated_at"],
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
            "doc_plan": "doc-plan.json",
            "metadata": "metadata.json",
            "raw_scan": "sources/project-scan.json",
            "file_hashes": "sources/file-hashes.json",
        },
        "recommended_read_order": [
            "manifest.json",
            "module-map.json",
            "api-index.json or component-index.json when locating a feature",
            "doc-plan.json when delegating documentation work",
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
                "changed": module["changed"],
                "api_path_count": len(module["api_paths"]),
                "candidate_class_count": len(module["candidate_classes"]),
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
    write_json(wiki_dir / "doc-plan.json", doc_plan)
    write_json(wiki_dir / "metadata.json", metadata)
    write_json(wiki_dir / "manifest.json", manifest)
    write_json(
        previous_hashes_path,
        {
            "schema_version": 1,
            "generated_at": scan["generated_at"],
            "root": str(root),
            "files": current_hashes,
        },
    )
    write_markdown_scaffold(wiki_dir, root, project_name, manifest, modules, api_index, metadata, args.mode)
    guard.check_timeout("update-registry")
    registry_path = update_wiki_registry(
        wiki_root,
        make_registry_record(
            project_name=project_name,
            project_type="backend",
            root=root,
            wiki_dir=wiki_dir,
            generated_at=scan["generated_at"],
            mode=args.mode,
            module_count=len(modules),
            component_count=sum(module["component_count"] for module in modules),
            api_path_count=api_index["api_path_count"],
        ),
    )
    pointer_path = (
        write_project_pointer(
            root=root,
            project_name=project_name,
            project_type="backend",
            wiki_dir=wiki_dir,
            registry_path=registry_path,
        )
        if args.write_project_pointer
        else None
    )
    guard.close(
        "completed",
        module_count=len(modules),
        api_path_count=api_index["api_path_count"],
        changed_module_count=len(changed_modules),
    )

    if args.print_summary:
        print(
            json.dumps(
                {
                    "project": project_name,
                    "wiki_dir": str(wiki_dir),
                    "wiki_root": str(wiki_root),
                    "wiki_location_source": destination.source,
                    "wiki_registry": str(registry_path),
                    "progress_log": str(guard.progress_path),
                    "project_pointer": str(pointer_path) if pointer_path else None,
                    "module_count": len(modules),
                    "changed_modules": changed_modules,
                    "api_path_count": api_index["api_path_count"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )

    return 0


def read_pom(path: Path) -> PomInfo:
    tree = ET.parse(path)
    root = tree.getroot()

    def text_at(element: ET.Element, child_name: str) -> str:
        child = find_child(element, child_name)
        return (child.text or "").strip() if child is not None else ""

    parent = find_child(root, "parent")
    group_id = text_at(root, "groupId") or (text_at(parent, "groupId") if parent is not None else "")
    version = text_at(root, "version") or (text_at(parent, "version") if parent is not None else "")
    artifact_id = text_at(root, "artifactId")
    description = text_at(root, "description")

    modules_node = find_child(root, "modules")
    modules = []
    if modules_node is not None:
        modules = [
            (child.text or "").strip()
            for child in list(modules_node)
            if strip_ns(child.tag) == "module" and (child.text or "").strip()
        ]

    props_node = find_child(root, "properties")
    properties = {}
    if props_node is not None:
        for child in list(props_node):
            properties[strip_ns(child.tag)] = (child.text or "").strip()

    dependencies = []
    dependencies_node = find_child(root, "dependencies")
    if dependencies_node is not None:
        for dep in list(dependencies_node):
            if strip_ns(dep.tag) != "dependency":
                continue
            dep_group = text_at(dep, "groupId")
            dep_artifact = text_at(dep, "artifactId")
            if dep_artifact:
                dependencies.append(f"{dep_group}:{dep_artifact}" if dep_group else dep_artifact)

    return PomInfo(path, group_id, artifact_id, version, description, modules, properties, dependencies)


def empty_pom(path: Path, module_name: str) -> PomInfo:
    return PomInfo(path, "", module_name, "", "", [], {}, [])


def collect_java_files(module_path: Path, guard: ScanRunGuard | None = None) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(module_path):
        if guard is not None:
            guard.check_timeout("walk-java-files", directory=str(Path(dirpath)))
        dirnames[:] = [name for name in dirnames if name not in IGNORE_DIRS]
        current = Path(dirpath)
        for filename in filenames:
            if filename.endswith(JAVA_SUFFIXES):
                files.append(current / filename)
    return sorted(files)


def find_child(element: ET.Element | None, name: str) -> ET.Element | None:
    if element is None:
        return None
    for child in list(element):
        if strip_ns(child.tag) == name:
            return child
    return None


def strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def scan_java_file(root: Path, path: Path, constant_index: dict[str, Any], max_file_size_bytes: int) -> dict[str, Any] | None:
    try:
        if max_file_size_bytes > 0 and path.stat().st_size > max_file_size_bytes:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    class_match = re.search(r"\b(?:class|interface|enum)\s+([A-Za-z_][A-Za-z0-9_]*)", text)
    class_name = class_match.group(1) if class_match else path.stem
    package_match = re.search(r"^\s*package\s+([A-Za-z0-9_.]+)\s*;", text, re.MULTILINE)
    package_name = package_match.group(1) if package_match else ""
    annotations = sorted(set(re.findall(r"@([A-Za-z_][A-Za-z0-9_]*)(?:\s*\(|\s|$)", text)))
    has_mapping_annotation = "Mapping" in text
    imports = extract_imports(text) if has_mapping_annotation else {"classes": {}, "static": {}, "static_wildcards": []}
    methods = extract_methods(text)
    api_paths = extract_api_paths(text, imports, constant_index) if has_mapping_annotation else []
    role = classify_role(class_name, annotations)

    return {
        "class_name": class_name,
        "package": package_name,
        "path": to_posix(path.relative_to(root)),
        "role": role,
        "annotations": annotations,
        "methods": methods[:40],
        "api_paths": api_paths,
        "score": score_class(class_name, annotations, api_paths),
    }


def build_string_constant_index(
    root: Path,
    java_files: list[Path],
    max_file_size_bytes: int,
    guard: ScanRunGuard | None = None,
) -> dict[str, Any]:
    raw_by_class: dict[str, dict[str, str]] = {}
    simple_by_class: dict[str, str] = {}

    for path in [item for item in java_files if is_probable_constant_file(item)]:
        if guard is not None:
            guard.check_timeout("read-string-constant-file", file=to_posix(path.relative_to(root)))
        try:
            if max_file_size_bytes > 0 and path.stat().st_size > max_file_size_bytes:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        class_match = re.search(r"\b(?:class|interface|enum)\s+([A-Za-z_][A-Za-z0-9_]*)", text)
        if not class_match:
            continue
        class_name = class_match.group(1)
        package_match = re.search(r"^\s*package\s+([A-Za-z0-9_.]+)\s*;", text, re.MULTILINE)
        package_name = package_match.group(1) if package_match else ""
        fq_class = f"{package_name}.{class_name}" if package_name else class_name
        constants = extract_string_constant_exprs(text)
        if constants:
            raw_by_class[fq_class] = constants
            simple_by_class[fq_class] = class_name

    resolved_by_class: dict[str, dict[str, str]] = {fq_class: {} for fq_class in raw_by_class}
    for _ in range(12):
        changed = False
        for fq_class, constants in raw_by_class.items():
            for name, expr in constants.items():
                if name in resolved_by_class[fq_class]:
                    continue
                value = resolve_string_expr(expr, fq_class, resolved_by_class)
                if value is not None:
                    resolved_by_class[fq_class][name] = value
                    changed = True
        if not changed:
            break

    by_fq_name: dict[str, str] = {}
    by_simple_ref: dict[str, list[str]] = {}
    for fq_class, constants in resolved_by_class.items():
        simple_class = simple_by_class.get(fq_class, fq_class.rsplit(".", 1)[-1])
        for name, value in constants.items():
            by_fq_name[f"{fq_class}.{name}"] = value
            by_simple_ref.setdefault(f"{simple_class}.{name}", []).append(value)

    return {
        "by_fq_name": by_fq_name,
        "by_simple_ref": {key: sorted(set(values)) for key, values in by_simple_ref.items()},
    }


def is_probable_constant_file(path: Path) -> bool:
    name = path.name.lower()
    rel = to_posix(path).lower()
    return (
        any(token in name for token in ("apipath", "path", "url", "uri", "endpoint", "constant"))
        or "/constant/" in rel
        or "/constants/" in rel
    )


def extract_string_constant_exprs(text: str) -> dict[str, str]:
    constants: dict[str, str] = {}
    pattern = re.compile(
        r"\b(?:public|protected|private)?\s*static\s+final\s+String\s+"
        r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?);",
        re.DOTALL,
    )
    for match in pattern.finditer(text):
        name = match.group(1)
        expr = match.group(2).strip()
        if len(expr) <= 2000:
            constants[name] = expr
    return constants


def resolve_string_expr(expr: str, fq_class: str, resolved_by_class: dict[str, dict[str, str]]) -> str | None:
    values: list[str] = []
    for raw_part in split_java_concat(expr):
        part = strip_java_expr_wrapper(raw_part)
        if not part:
            continue
        if part.startswith('"') and part.endswith('"'):
            literal = decode_java_string_literal(part)
            if literal is None:
                return None
            values.append(literal)
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part):
            value = resolved_by_class.get(fq_class, {}).get(part)
            if value is None:
                return None
            values.append(value)
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+", part):
            class_ref, const_name = part.rsplit(".", 1)
            matches = []
            for candidate_class, constants in resolved_by_class.items():
                if candidate_class.endswith(f".{class_ref}") or candidate_class == class_ref:
                    value = constants.get(const_name)
                    if value is not None:
                        matches.append(value)
            value = matches[0] if len(set(matches)) == 1 else None
            if value is None:
                return None
            values.append(value)
            continue
        return None
    return "".join(values)


def split_java_concat(expr: str) -> list[str]:
    parts: list[str] = []
    buffer: list[str] = []
    in_string = False
    escaped = False
    for char in expr:
        if char == "\\" and in_string:
            escaped = not escaped
            buffer.append(char)
            continue
        if char == '"' and not escaped:
            in_string = not in_string
        if char == "+" and not in_string:
            parts.append("".join(buffer).strip())
            buffer = []
        else:
            buffer.append(char)
        if char != "\\":
            escaped = False
    if buffer:
        parts.append("".join(buffer).strip())
    return parts


def strip_java_expr_wrapper(value: str) -> str:
    value = re.sub(r"/\*.*?\*/", "", value, flags=re.DOTALL).strip()
    while value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
    return value


def decode_java_string_literal(value: str) -> str | None:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value[1:-1]


def extract_imports(text: str) -> dict[str, Any]:
    imports: dict[str, Any] = {"classes": {}, "static": {}, "static_wildcards": []}
    for match in re.finditer(r"^\s*import\s+(static\s+)?([A-Za-z_][A-Za-z0-9_.]*(?:\.\*)?)\s*;", text, re.MULTILINE):
        is_static = bool(match.group(1))
        target = match.group(2)
        if is_static:
            if target.endswith(".*"):
                imports["static_wildcards"].append(target[:-2])
            else:
                class_name, const_name = target.rsplit(".", 1)
                imports["static"][const_name] = target
        else:
            imports["classes"][target.rsplit(".", 1)[-1]] = target
    return imports


def attach_component_id(module_name: str, fact: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(fact)
    enriched["component_id"] = make_component_id(module_name, enriched)
    return enriched


def make_component_id(module_name: str, component: dict[str, Any]) -> str:
    return f"component:{module_name}:{component.get('path', '')}#{component.get('class_name', '')}"


def build_component_index(project_name: str, generated_at: str, modules: list[dict[str, Any]]) -> dict[str, Any]:
    components: dict[str, dict[str, Any]] = {}
    by_module: dict[str, list[str]] = {}
    by_role: dict[str, list[str]] = {}

    for module in sorted(modules, key=lambda item: item["name"]):
        module_ids: list[str] = []
        for component in module.get("components", []):
            component_id = component["component_id"]
            role = component.get("role") or "Other"
            components[component_id] = {
                "component_id": component_id,
                "module": module["name"],
                "module_path": module["path"],
                "module_wiki_page": module["wiki_page"],
                "class_name": component["class_name"],
                "package": component["package"],
                "role": role,
                "path": component["path"],
                "annotations": component["annotations"],
                "methods": component["methods"],
                "api_paths": component["api_paths"],
            }
            module_ids.append(component_id)
            by_role.setdefault(role, []).append(component_id)
        by_module[module["name"]] = sorted(module_ids)

    return {
        "schema_version": 1,
        "project": project_name,
        "project_type": "backend",
        "generated_at": generated_at,
        "component_count": len(components),
        "components": dict(sorted(components.items())),
        "by_module": dict(sorted(by_module.items())),
        "by_role": {role: sorted(ids) for role, ids in sorted(by_role.items())},
    }


def build_api_index(project_name: str, generated_at: str, modules: list[dict[str, Any]]) -> dict[str, Any]:
    api_paths: list[dict[str, Any]] = []
    by_path: dict[str, list[dict[str, str]]] = {}

    for module in sorted(modules, key=lambda item: item["name"]):
        for component in module.get("components", []):
            for api_path in component.get("api_paths", []):
                entry = {
                    "path": api_path,
                    "module": module["name"],
                    "component_id": component["component_id"],
                    "class_name": component["class_name"],
                    "source": component["path"],
                    "module_wiki_page": module["wiki_page"],
                }
                api_paths.append(entry)
                by_path.setdefault(api_path, []).append(
                    {
                        "module": module["name"],
                        "component_id": component["component_id"],
                        "source": component["path"],
                    }
                )

    api_paths.sort(key=lambda item: (item["path"], item["module"], item["source"]))
    return {
        "schema_version": 1,
        "project": project_name,
        "project_type": "backend",
        "generated_at": generated_at,
        "api_path_count": len(api_paths),
        "api_paths": api_paths,
        "by_path": {path: sorted(entries, key=lambda item: (item["module"], item["source"])) for path, entries in sorted(by_path.items())},
    }


def build_module_tree(
    project_name: str,
    generated_at: str,
    modules: list[dict[str, Any]],
    max_leaf_components: int,
) -> dict[str, Any]:
    project_children: list[dict[str, Any]] = []
    processing_order: list[str] = []
    module_groups: dict[str, list[dict[str, Any]]] = {}

    for module in sorted(modules, key=lambda item: item["name"]):
        groups = split_component_groups(module, max_leaf_components)
        module_groups[module["name"]] = groups
        group_nodes: list[dict[str, Any]] = []
        if groups:
            for group in groups:
                group_nodes.append(
                    {
                        "id": group["id"],
                        "type": "component-group",
                        "name": group["name"],
                        "module": module["name"],
                        "component_count": group["component_count"],
                        "components": group["components"],
                    }
                )
                processing_order.append(group["id"])

        module_node = {
            "id": module_tree_node_id(module["name"]),
            "type": "maven-module",
            "name": module["name"],
            "path": module["path"],
            "wiki_page": module["wiki_page"],
            "component_count": module["component_count"],
            "candidate_components": [cls["component_id"] for cls in module["candidate_classes"]],
            "components": [] if group_nodes else [component["component_id"] for component in module.get("components", [])],
            "children": group_nodes,
        }
        project_children.append(module_node)
        processing_order.append(module_node["id"])

    root_node = {
        "id": f"project:{safe_id(project_name)}",
        "type": "project",
        "name": project_name,
        "children": project_children,
    }
    processing_order.append(root_node["id"])

    return {
        "schema_version": 1,
        "project": project_name,
        "project_type": "backend",
        "generated_at": generated_at,
        "strategy": "leaf-component-groups -> module rollups -> project overview",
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
    tasks: list[dict[str, Any]] = []
    processing_order: list[str] = []
    module_task_ids: list[str] = []
    machine_indexes = [
        "manifest.json",
        "module-map.json",
        "module-tree.json",
        "component-index.json",
        "api-index.json",
        "sources/project-scan.json",
    ]

    for module in sorted(modules, key=lambda item: item["name"]):
        module_dependencies: list[str] = []
        group_pages: list[str] = []
        for group in module_tree["module_groups"].get(module["name"], []):
            task_id = group_doc_task_id(module["name"], group["name"])
            page = f"{MODULE_DOC_DIR}/{safe_page_name(module['name'])}-{safe_page_name(group['name'])}.md"
            group_pages.append(page)
            tasks.append(
                make_doc_task(
                    task_id=task_id,
                    kind="component-group-doc",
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
                    executor_role="component-documenter",
                )
            )
            module_dependencies.append(task_id)
            processing_order.append(task_id)

        module_task_id = module_doc_task_id(module["name"])
        module_task_ids.append(module_task_id)
        tasks.append(
            make_doc_task(
                task_id=module_task_id,
                kind="module-rollup-doc" if module_dependencies else "module-doc",
                title=module["name"],
                depends_on=module_dependencies,
                inputs={
                    "module": module["name"],
                    "component_ids": [component["component_id"] for component in module.get("components", [])],
                    "candidate_component_ids": [cls["component_id"] for cls in module["candidate_classes"]],
                    "source_evidence": top_source_files(module),
                    "group_pages": group_pages,
                    "machine_indexes": machine_indexes,
                },
                outputs={"wiki_page": module["wiki_page"]},
                allowed_writes=[module["wiki_page"], "log.md"],
                executor_role="module-documenter",
            )
        )
        processing_order.append(module_task_id)

    overview_specs = [
        ("doc:overview", "project-overview-doc", "Project Overview", "wiki/overview/项目总览.md", module_task_ids),
        ("doc:architecture", "architecture-doc", "Architecture Overview", "wiki/architecture/架构总览.md", module_task_ids),
        ("doc:concepts", "concept-glossary-doc", "Core Concepts", "wiki/concepts/核心概念.md", module_task_ids),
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
                executor_role="project-documenter",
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
        "project_type": "backend",
        "generated_at": generated_at,
        "root": str(root),
        "wiki_dir": str(wiki_dir),
        "strategy": "Process leaf tasks first, then module rollups, then project-level pages.",
        "handoff_contract": build_a2a_contract(),
        "processing_order": processing_order,
        "tasks": tasks,
    }


def build_metadata(
    *,
    root: Path,
    wiki_dir: Path,
    root_pom: PomInfo,
    modules: list[dict[str, Any]],
    generated_at: str,
    mode: str,
    changed_modules: list[str],
    max_candidates: int,
    max_leaf_components: int,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "project": root_pom.artifact_id or root.name,
        "project_type": "backend",
        "generated_at": generated_at,
        "generator": {
            "name": "build-wiki.scan_maven_project",
            "version": 4,
            "capabilities": [
                "maven-module-scan",
                "custom-mapping-scan",
                "java-string-constant-resolution",
                "scan-lock",
                "runtime-timeout",
                "progress-log",
                "large-file-skip",
                "component-index",
                "api-index",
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
        "limits": {
            "max_candidates": max_candidates,
            "max_leaf_components": max_leaf_components,
        },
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

    (wiki_dir / "index.md").write_text(render_index_page(project_name, manifest, modules, api_index), encoding="utf-8")
    (wiki_dir / "SCHEMA.md").write_text(render_schema_page(project_name), encoding="utf-8")
    (wiki_dir / "wiki/overview/项目总览.md").write_text(render_overview_page(project_name, root, modules, metadata), encoding="utf-8")
    (wiki_dir / "wiki/architecture/架构总览.md").write_text(render_architecture_page(project_name, modules), encoding="utf-8")
    (wiki_dir / "wiki/concepts/核心概念.md").write_text(render_concepts_page(project_name, modules), encoding="utf-8")
    write_legacy_notice(wiki_dir)
    append_log(wiki_dir, project_name, mode, modules, api_index, metadata)


def render_module_page(module: dict[str, Any]) -> str:
    candidates = module.get("candidate_classes", [])[:12]
    api_paths = module.get("api_paths", [])[:30]
    role_counts: dict[str, int] = {}
    for component in module.get("components", []):
        role = component.get("role") or "Other"
        role_counts[role] = role_counts.get(role, 0) + 1

    lines = [
        f"# {module['name']}",
        "",
        "> 这是由 build-wiki 扫描器生成的事实入口页：用于定位类、API、方法和证据文件；具体业务规则仍需回到源码复核。",
        "",
        "## 模块定位",
        "",
        f"- 模块路径：`{module.get('path') or '.'}`",
        f"- Maven artifact：`{module.get('artifact_id') or module['name']}`",
        f"- Java 文件数：{module.get('java_file_count', 0)}",
        f"- 组件/类数量：{module.get('component_count', 0)}",
        f"- API 入口数量：{len(module.get('api_paths', []))}",
        "",
        "## API 与入口",
        "",
    ]
    if api_paths:
        for api_path in api_paths:
            lines.append(f"- `{api_path}`")
        if len(module.get("api_paths", [])) > len(api_paths):
            lines.append(f"- 其余 {len(module['api_paths']) - len(api_paths)} 条请查 `api-index.json`。")
    else:
        lines.append("- 扫描器未发现 Mapping 注解路径；可从 `component-index.json` 按 Controller/Service 类继续定位。")

    lines.extend(["", "## 核心候选类", "", "| 类名 | 类型 | 源码 | 方法线索 | API 线索 |", "|------|------|------|------|------|"])
    if candidates:
        for item in candidates:
            methods = ", ".join(f"`{method}`" for method in item.get("methods", [])[:6]) or "-"
            api_preview = ", ".join(f"`{path}`" for path in item.get("api_paths", [])[:4]) or "-"
            lines.append(
                f"| {item.get('class_name', '')} | {item.get('role', 'Other')} | `{item.get('path', '')}` | {methods} | {api_preview} |"
            )
    else:
        lines.append("| - | - | - | - | - |")

    lines.extend(["", "## 组件分布", ""])
    if role_counts:
        for role, count in sorted(role_counts.items(), key=lambda pair: (-pair[1], pair[0])):
            lines.append(f"- {role}: {count}")
    else:
        lines.append("- 暂无组件统计。")

    dependencies = module.get("dependencies", [])[:20]
    lines.extend(["", "## Maven 依赖", ""])
    if dependencies:
        for dependency in dependencies:
            lines.append(f"- `{dependency}`")
        if len(module.get("dependencies", [])) > len(dependencies):
            lines.append(f"- 其余 {len(module['dependencies']) - len(dependencies)} 项请查 `module-map.json`。")
    else:
        lines.append("- pom 中未记录直接 dependencies，或该模块没有 pom。")

    evidence = top_source_files(module)[:12]
    lines.extend(["", "## 证据来源", ""])
    if evidence:
        for source in evidence:
            lines.append(f"- `{source}`")
    else:
        lines.append("- 暂无候选源码。")

    lines.extend(
        [
            "",
            "## 未确认事项",
            "",
            "- 本页不声称完整业务链路，只提供定位证据；改规则、参数语义、性能瓶颈时仍应读取上方源码并运行相关测试。",
            "",
        ]
    )
    return "\n".join(lines)


def render_index_page(project_name: str, manifest: dict[str, Any], modules: list[dict[str, Any]], api_index: dict[str, Any]) -> str:
    lines = [
        f"# {project_name} Wiki",
        "",
        "## 先读什么",
        "",
        "1. `manifest.json`：项目入口、索引位置、模块页路径。",
        "2. `module-map.json`：按模块找候选类、依赖、API。",
        "3. `api-index.json`：按后端路径或常量名定位 Controller/Endpoint。",
        "4. `component-index.json`：按类名、角色、源码路径定位具体文件。",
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
            f"- API 入口数：{api_index.get('api_path_count', 0)}",
            f"- 组件/类数量：{sum(module.get('component_count', 0) for module in modules)}",
            "",
            "## 模块页",
            "",
        ]
    )
    for module in sorted(modules, key=lambda item: item["name"]):
        lines.append(
            f"- [{module['name']}]({module['wiki_page']}): "
            f"{module.get('component_count', 0)} 类，{len(module.get('api_paths', []))} API"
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
            "- `module-map.json`：模块到候选类、依赖、API 的映射。",
            "- `component-index.json`：类/组件级事实，适合按类名、Controller、Service、DTO 搜索。",
            "- `api-index.json`：后端 API 路径或未解析常量到源码的映射。",
            "- `module-tree.json`：模块和组件分组，用于拆分 A2A 文档任务。",
            "- `doc-plan.json`：可委托给便宜执行模型的结构化任务合同。",
            "- `sources/project-scan.json`：原始扫描事实，供复核。",
            "",
            "## Markdown 页面",
            "",
            "- `index.md` 是入口，不应全文读取所有模块页。",
            "- `wiki/modules/*.md` 是事实定位页，职责说明必须能回到源码证据。",
            "- `wiki/overview`、`wiki/architecture`、`wiki/concepts` 是项目级导航，不能替代源码验证。",
            "",
        ]
    )


def render_overview_page(project_name: str, root: Path, modules: list[dict[str, Any]], metadata: dict[str, Any]) -> str:
    top_api_modules = sorted(modules, key=lambda item: len(item.get("api_paths", [])), reverse=True)[:10]
    top_size_modules = sorted(modules, key=lambda item: item.get("component_count", 0), reverse=True)[:10]
    lines = [
        f"# {project_name} 项目总览",
        "",
        "## 项目入口",
        "",
        f"- 源码根目录：`{root}`",
        f"- 生成器：`{metadata.get('generator', {}).get('name', '')}` v{metadata.get('generator', {}).get('version', '')}",
        f"- 模块数：{len(modules)}",
        f"- 组件/类数量：{sum(module.get('component_count', 0) for module in modules)}",
        "",
        "## 新人阅读路径",
        "",
        "1. 先读 `manifest.json` 和 `module-map.json`，按需求关键词定位模块。",
        "2. 如果需求给了 URL 或接口名，直接查 `api-index.json`。",
        "3. 如果需求给了类名、Controller、Service、DTO，查 `component-index.json`。",
        "4. 再读相关 `wiki/modules/*.md`，最后回到源码验证业务逻辑。",
        "",
        "## API 较多的模块",
        "",
    ]
    for module in top_api_modules:
        lines.append(f"- `{module['name']}`: {len(module.get('api_paths', []))} API，模块页 `{module['wiki_page']}`")
    lines.extend(["", "## 类数量较多的模块", ""])
    for module in top_size_modules:
        lines.append(f"- `{module['name']}`: {module.get('component_count', 0)} 类，模块页 `{module['wiki_page']}`")
    lines.append("")
    return "\n".join(lines)


def render_architecture_page(project_name: str, modules: list[dict[str, Any]]) -> str:
    role_totals: dict[str, int] = {}
    for module in modules:
        for component in module.get("components", []):
            role = component.get("role") or "Other"
            role_totals[role] = role_totals.get(role, 0) + 1

    lines = [
        f"# {project_name} 架构总览",
        "",
        "## 模块扫描视图",
        "",
        "| 模块 | 类数量 | API 数 | 候选核心类 |",
        "|------|------:|------:|------|",
    ]
    for module in sorted(modules, key=lambda item: item["name"]):
        candidates = ", ".join(item.get("class_name", "") for item in module.get("candidate_classes", [])[:4]) or "-"
        lines.append(f"| `{module['name']}` | {module.get('component_count', 0)} | {len(module.get('api_paths', []))} | {candidates} |")

    lines.extend(["", "## 角色分布", ""])
    for role, count in sorted(role_totals.items(), key=lambda pair: (-pair[1], pair[0])):
        lines.append(f"- {role}: {count}")

    lines.extend(
        [
            "",
            "## 使用边界",
            "",
            "- 当前架构页来自静态扫描，能说明模块、类、注解、API 入口和 Maven 依赖。",
            "- 它不等同于精确运行时调用图；跨模块调用链和性能瓶颈仍需结合源码、日志或链路追踪复核。",
            "",
        ]
    )
    return "\n".join(lines)


def render_concepts_page(project_name: str, modules: list[dict[str, Any]]) -> str:
    concepts = [
        ("Controller/Endpoint", "对外 HTTP/RPC 入口，优先在 `api-index.json` 或 Controller 角色组件中定位。"),
        ("Service", "业务服务类，通常承载规则、编排、校验或查询逻辑。"),
        ("Mapper/Repository", "数据访问层，适合继续定位 SQL、表或持久化对象。"),
        ("DTO/VO/DO", "接口入参、出参或领域数据载体；参数语义通常要回到源码字段和调用处确认。"),
        ("API 常量", "项目中大量 API 路径通过 `ApiPath.X` 等常量声明，扫描器会尽量解析成真实路径。"),
    ]
    lines = [f"# {project_name} 核心概念", "", "| 概念 | 定位方式 |", "|------|------|"]
    for name, description in concepts:
        lines.append(f"| {name} | {description} |")

    modules_with_api = [module for module in modules if module.get("api_paths")]
    lines.extend(["", "## API 入口模块", ""])
    for module in sorted(modules_with_api, key=lambda item: len(item.get("api_paths", [])), reverse=True)[:20]:
        lines.append(f"- `{module['name']}`: {len(module.get('api_paths', []))} 条 API，见 `{module['wiki_page']}`。")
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
    api_index: dict[str, Any],
    metadata: dict[str, Any],
) -> None:
    log_path = wiki_dir / "log.md"
    line = (
        f"- {now_iso()} `{project_name}` {mode}: "
        f"{len(modules)} modules, {sum(module.get('component_count', 0) for module in modules)} components, "
        f"{api_index.get('api_path_count', 0)} API paths, generator v{metadata.get('generator', {}).get('version', '')}.\n"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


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
        "planner": "Codex or another high-capability planner selects task ids from doc-plan.json.",
        "executor": "A cheaper bounded executor receives exactly one task object plus the referenced files.",
        "reviewer": "Planner verifies outputs against evidence before accepting or scheduling dependent tasks.",
        "task_state": ["pending", "in_progress", "completed", "blocked"],
    }


def split_component_groups(module: dict[str, Any], max_leaf_components: int) -> list[dict[str, Any]]:
    components = sorted(module.get("components", []), key=lambda item: item["path"])
    if len(components) <= max_leaf_components:
        return []

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for component in components:
        grouped.setdefault(component_group_key(component), []).append(component)

    if len(grouped) <= 1:
        chunked_groups: list[dict[str, Any]] = []
        for index in range(0, len(components), max_leaf_components):
            chunk = components[index : index + max_leaf_components]
            chunked_groups.append(make_component_group(module["name"], "chunk", f"chunk-{len(chunked_groups) + 1}", chunk))
        return chunked_groups

    return [
        make_component_group(module["name"], kind, key, members)
        for (kind, key), members in sorted(grouped.items(), key=lambda item: (item[0][0], item[0][1]))
    ]


def component_group_key(component: dict[str, Any]) -> tuple[str, str]:
    role = component.get("role") or "Other"
    if role != "Other":
        return ("role", role)
    package_name = component.get("package") or "default-package"
    package_parts = package_name.split(".")
    return ("package", ".".join(package_parts[:3]) or "default-package")


def make_component_group(module_name: str, kind: str, key: str, components: list[dict[str, Any]]) -> dict[str, Any]:
    name = f"{kind}:{key}"
    return {
        "id": f"group:{safe_id(module_name)}:{safe_id(name)}",
        "name": name,
        "kind": kind,
        "key": key,
        "module": module_name,
        "component_count": len(components),
        "components": [component["component_id"] for component in components],
        "source_files": sorted({component["path"] for component in components}),
    }


def top_source_files(module: dict[str, Any], limit: int = 8) -> list[str]:
    paths: list[str] = []
    for cls in module.get("candidate_classes", []):
        if cls["path"] not in paths:
            paths.append(cls["path"])
    for component in module.get("components", []):
        if len(paths) >= limit:
            break
        if component["path"] not in paths:
            paths.append(component["path"])
    return paths[:limit]


def module_tree_node_id(module_name: str) -> str:
    return f"module:{safe_id(module_name)}"


def module_doc_task_id(module_name: str) -> str:
    return f"doc:module:{safe_id(module_name)}"


def group_doc_task_id(module_name: str, group_name: str) -> str:
    return f"doc:group:{safe_id(module_name)}:{safe_id(group_name)}"


def safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.:-]+", "-", value).strip("-") or "item"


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


def classify_role(class_name: str, annotations: list[str]) -> str:
    names = [class_name, *annotations]
    for role, hints in ROLE_RULES:
        if any(any(hint in name for hint in hints) for name in names):
            return role
    return "Other"


def score_class(class_name: str, annotations: list[str], api_paths: list[str]) -> int:
    score = 0
    joined = " ".join([class_name, *annotations])
    for index, hint in enumerate(CORE_NAME_HINTS):
        if hint in joined:
            score += max(1, len(CORE_NAME_HINTS) - index)
    if api_paths:
        score += 50
    if any(annotation in ("RestController", "Controller") for annotation in annotations):
        score += 40
    if "Service" in annotations:
        score += 25
    if any(annotation in ("Mapper", "Repository") for annotation in annotations):
        score += 20
    return score


def select_core_candidates(class_facts: list[dict[str, Any]], max_candidates: int) -> list[dict[str, Any]]:
    ranked = sorted(class_facts, key=lambda item: (-item["score"], item["path"]))
    candidates = [item for item in ranked if item["score"] > 0]
    if len(candidates) < min(max_candidates, len(ranked)):
        seen = {item["path"] for item in candidates}
        candidates.extend(item for item in ranked if item["path"] not in seen)
    return [
        {key: value for key, value in item.items() if key != "score"}
        for item in candidates[:max_candidates]
    ]


def extract_api_paths(text: str, imports: dict[str, Any], constant_index: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for match in MAPPING_ANNOTATION_RE.finditer(text):
        annotation = match.group(1)
        body = match.group(2) or ""
        quoted = re.findall(r'"([^"]+)"', body)
        constant_refs = re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b", body)
        bare_refs = re.findall(r"(?<!\.)\b[A-Z][A-Z0-9_]{2,}\b", body)
        if not quoted and not constant_refs and not bare_refs and annotation == "RequestMapping":
            paths.append("@RequestMapping")
        for value in quoted:
            if looks_like_api_path(value) or annotation != "RequestMapping":
                paths.append(value)
        for value in constant_refs:
            resolved = resolve_qualified_constant(value, imports, constant_index)
            if resolved and looks_like_api_path(resolved):
                paths.append(normalize_api_path(resolved))
            elif looks_like_path_ref(value):
                paths.append(value)
        for value in bare_refs:
            resolved = resolve_static_constant(value, imports, constant_index)
            if resolved and looks_like_api_path(resolved):
                paths.append(normalize_api_path(resolved))
            elif looks_like_path_ref(value):
                paths.append(value)
    return sorted(set(paths))


def resolve_qualified_constant(ref: str, imports: dict[str, Any], constant_index: dict[str, Any]) -> str | None:
    by_fq_name = constant_index.get("by_fq_name", {})
    by_simple_ref = constant_index.get("by_simple_ref", {})
    if ref in by_fq_name:
        return by_fq_name[ref]

    class_ref, const_name = ref.rsplit(".", 1)
    imported_class = imports.get("classes", {}).get(class_ref)
    if imported_class:
        value = by_fq_name.get(f"{imported_class}.{const_name}")
        if value is not None:
            return value

    simple_values = by_simple_ref.get(ref, [])
    if len(simple_values) == 1:
        return simple_values[0]
    return None


def resolve_static_constant(ref: str, imports: dict[str, Any], constant_index: dict[str, Any]) -> str | None:
    by_fq_name = constant_index.get("by_fq_name", {})
    static_import = imports.get("static", {}).get(ref)
    if static_import:
        return by_fq_name.get(static_import)

    for wildcard_class in imports.get("static_wildcards", []):
        value = by_fq_name.get(f"{wildcard_class}.{ref}")
        if value is not None:
            return value
    return None


def looks_like_api_path(value: str) -> bool:
    normalized = normalize_api_path(value)
    return "/" in normalized and not re.fullmatch(r"[0-9._-]+", normalized)


def normalize_api_path(value: str) -> str:
    value = value.strip()
    if value.startswith("http://") or value.startswith("https://"):
        return value
    if value and not value.startswith("/") and "/" in value:
        value = f"/{value}"
    value = re.sub(r"(?<!:)//+", "/", value)
    return value


def looks_like_path_ref(ref: str) -> bool:
    upper = ref.upper()
    return any(token in upper for token in ("PATH", "URL", "URI", "ENDPOINT")) or upper.startswith("API_") or ".API_" in upper


def extract_methods(text: str) -> list[str]:
    methods: set[str] = set()
    pattern = re.compile(
        r"^\s*(?:@\w+(?:\([^)]{0,200}\))?\s*)*"
        r"(?:public|protected|private)\s+"
        r"(?:static\s+)?"
        r"(?:[\w<>\[\],.?]+\s+)+"
        r"([A-Za-z_][A-Za-z0-9_]*)\s*\("
    )
    for line in text.splitlines():
        if "(" not in line or not any(token in line for token in ("public", "protected", "private")):
            continue
        if len(line) > 800:
            line = line[:800]
        match = pattern.search(line)
        if match:
            methods.add(match.group(1))
        if len(methods) >= 80:
            break
    return sorted(methods)[:40]


def collect_api_paths(candidates: list[dict[str, Any]]) -> list[str]:
    values = []
    for candidate in candidates:
        values.extend(candidate.get("api_paths", []))
    return sorted(set(values))


def safe_page_name(value: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", value, flags=re.UNICODE).strip("-") or "module"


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
