#!/usr/bin/env python3
"""Scan a Maven multi-module Java project into WikiLab machine-readable facts.

This script is intentionally deterministic and dependency-free. It does not
build the project, execute Maven, or modify source files.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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
API_ANNOTATIONS = (
    "RequestMapping",
    "GetMapping",
    "PostMapping",
    "PutMapping",
    "DeleteMapping",
    "PatchMapping",
)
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
    parser.add_argument("--root", default=".", help="Project root containing pom.xml.")
    parser.add_argument(
        "--wiki-dir",
        help="Wiki output directory. Defaults to ../WikiLab/{artifactId}.",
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
    parser.add_argument("--print-summary", action="store_true")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    pom_path = root / "pom.xml"
    if not pom_path.exists():
        raise SystemExit(f"pom.xml not found: {pom_path}")

    root_pom = read_pom(pom_path)
    project_name = root_pom.artifact_id or root.name
    wiki_dir = Path(args.wiki_dir).resolve() if args.wiki_dir else root.parent / "WikiLab" / project_name
    sources_dir = wiki_dir / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)

    previous_hashes_path = sources_dir / "file-hashes.json"
    previous_hashes = read_json(previous_hashes_path).get("files", {})

    modules = []
    current_hashes: dict[str, str] = {}
    changed_modules: list[str] = []

    for module_name in root_pom.modules:
        module_path = root / module_name
        module_pom = read_pom(module_path / "pom.xml") if (module_path / "pom.xml").exists() else empty_pom(module_path / "pom.xml", module_name)
        java_files = collect_java_files(module_path)
        class_facts = [scan_java_file(root, path) for path in java_files]
        class_facts = [fact for fact in class_facts if fact]
        class_facts = [attach_component_id(module_name, fact) for fact in class_facts]
        candidates = select_core_candidates(class_facts, args.max_candidates)

        module_changed = False
        for path in [module_path / "pom.xml", *java_files]:
            if not path.exists() or path.is_dir():
                continue
            rel = to_posix(path.relative_to(root))
            digest = sha256_file(path)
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
                "api_paths": collect_api_paths(candidates),
                "changed": module_changed,
                "wiki_page": f"wiki/模块/{safe_page_name(module_name)}.md",
            }
        )

    scan = {
        "schema_version": 1,
        "generated_at": now_iso(),
        "mode": args.mode,
        "project": {
            "type": "backend",
            "root": str(root),
            "wiki_dir": str(wiki_dir),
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

    if args.print_summary:
        print(
            json.dumps(
                {
                    "project": project_name,
                    "wiki_dir": str(wiki_dir),
                    "module_count": len(modules),
                    "changed_modules": changed_modules,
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


def collect_java_files(module_path: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(module_path):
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


def scan_java_file(root: Path, path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    class_match = re.search(r"\b(?:class|interface|enum)\s+([A-Za-z_][A-Za-z0-9_]*)", text)
    class_name = class_match.group(1) if class_match else path.stem
    package_match = re.search(r"^\s*package\s+([A-Za-z0-9_.]+)\s*;", text, re.MULTILINE)
    package_name = package_match.group(1) if package_match else ""
    annotations = sorted(set(re.findall(r"@([A-Za-z_][A-Za-z0-9_]*)(?:\s*\(|\s|$)", text)))
    methods = extract_methods(text)
    api_paths = extract_api_paths(text)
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
        ("doc:overview", "project-overview-doc", "Project Overview", "wiki/overview/project-overview.md", module_task_ids),
        ("doc:architecture", "architecture-doc", "Architecture Overview", "wiki/architecture/architecture-overview.md", module_task_ids),
        ("doc:concepts", "concept-glossary-doc", "Core Concepts", "wiki/concepts/core-concepts.md", module_task_ids),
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
            "version": 2,
            "capabilities": [
                "maven-module-scan",
                "component-index",
                "api-index",
                "module-tree",
                "doc-plan",
                "a2a-task-contract",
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


def extract_api_paths(text: str) -> list[str]:
    paths: list[str] = []
    annotation_names = "|".join(API_ANNOTATIONS)
    pattern = rf"@({annotation_names})\s*(?:\(([^)]{{0,500}})\))?"
    for match in re.finditer(pattern, text):
        annotation = match.group(1)
        body = match.group(2) or ""
        quoted = re.findall(r'"([^"]+)"', body)
        constant_refs = re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b", body)
        if not quoted and annotation == "RequestMapping":
            paths.append("@RequestMapping")
        for value in quoted:
            if value.startswith("/") or annotation != "RequestMapping":
                paths.append(value)
        for value in constant_refs:
            paths.append(value)
    return sorted(set(paths))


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


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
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
