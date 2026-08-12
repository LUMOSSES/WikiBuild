---
name: build-wiki
description: "构建或增量更新 WikiLab 项目知识库，用机器索引降低大项目上下文开销，支持 Maven/Spring Boot 后端和 Vue/Spark 前端。Use when: 构建Wiki, 项目知识库, 扫描前端项目, 扫描后端项目, 生成项目索引, 降低上下文成本, 模块/API/路由定位, 需求影响分析, 架构梳理, A2A任务拆分, build wiki, reduce repo context cost, create machine-readable project indexes. Produces manifest/module/component/API/route/doc-plan indexes and a shared WikiLab registry."
---

# Build Wiki

Build a lightweight WikiLab knowledge base for a backend or frontend repository. The goal is not long-form documentation. The goal is a compact project memory layer that later agents can search before reading source code.

## Hard Rules

1. Do not modify business source or project configuration files.
2. Do not run build, publish, package install, migration, or deployment commands.
3. Write generated documentation only under the selected WikiLab directory.
4. Treat scanner output as facts, not business conclusions.
5. Verify important claims against source before editing code or making strong statements.
6. Write `.wikibuild.json` in a project root only when the user explicitly approves `--write-project-pointer`.
7. Do not wrap scanner execution in extra parallel Python workers unless the user explicitly asks for parallel orchestration.
8. Keep the default runtime guard enabled; only use `--max-runtime-seconds 0` after explicit user approval.

## Project Types

- Maven/Spring Boot backend: use `scripts/scan_maven_project.py`.
- Vue/Spark frontend: use `scripts/scan_frontend_project.py`.
- Other repositories: use the closest scanner only for orientation, and state the limits.

## First Scan Location Rule

Before the first scan, if the user has not specified a Wiki location, ask:

```text
Where should the WikiLab knowledge base live? Prefer a directory outside the business repository, such as D:\WikiLab or a shared WikiLab folder.
```

Resolve the output location in this order:

1. `--wiki-dir`: exact project Wiki directory.
2. `--wiki-root`: shared WikiLab root; output becomes `<wiki-root>/<project-name>`.
3. Project config `wiki_dir` or `wiki_root`.
4. `WIKILAB_HOME` environment variable.
5. `~/.wikibuild/config.json` with `{"wiki_root": "..."}`.
6. Safe default: `<project-parent>/WikiLab/<project-name>`.

Use `--save-wiki-root` only after the user confirms that the selected root should become the local default for future scans.

## Output Layout

```text
WikiLab/
  index.md
  _registry.json
  {project}/
    index.md
    manifest.json
    module-map.json
    module-tree.json
    component-index.json
    api-index.json
    route-index.json        # frontend projects
    doc-plan.json
    metadata.json
    sources/
      project-scan.json
      file-hashes.json
    wiki/
      overview/
      architecture/
      concepts/
      modules/
      decisions/
```

The scanners also create root-level `WikiLab/index.md` and `WikiLab/_registry.json` so multiple project Wikis can be discovered from one entrypoint. Generated pages are navigation aids; they do not replace source verification.

## Scan Commands

Backend:

```bash
python "<skill-dir>/scripts/scan_maven_project.py" --root "<project-root>" --wiki-root "<wikilab-root>" --mode full --print-summary
```

Frontend:

```bash
python "<skill-dir>/scripts/scan_frontend_project.py" --root "<project-root>" --wiki-root "<wikilab-root>" --mode full --print-summary
```

Incremental mode:

```bash
python "<skill-dir>/scripts/scan_maven_project.py" --root "<project-root>" --wiki-root "<wikilab-root>" --mode changed-only --print-summary
python "<skill-dir>/scripts/scan_frontend_project.py" --root "<project-root>" --wiki-root "<wikilab-root>" --mode changed-only --print-summary
```

Runtime safety options:

```bash
python "<skill-dir>/scripts/scan_maven_project.py" --root "<project-root>" --wiki-root "<wikilab-root>" --max-runtime-seconds 3600 --max-file-size-bytes 1000000 --print-summary
```

Save a confirmed default WikiLab root:

```bash
python "<skill-dir>/scripts/scan_maven_project.py" --root "<project-root>" --wiki-root "<wikilab-root>" --save-wiki-root --mode full --print-summary
```

Project config example:

```bash
python "<skill-dir>/scripts/scan_frontend_project.py" --project-config "<skill-dir>/configs/example-projects.json" --project demo-frontend --mode changed-only --print-summary
python "<skill-dir>/scripts/scan_maven_project.py" --project-config "<skill-dir>/configs/example-projects.json" --project demo-backend --mode changed-only --print-summary
```

For local private paths, copy `configs/example-projects.json` to `configs/local-projects.json`. Do not commit local mapping files.

For Chinese usage guidance, read `references/quickstart.zh-CN.md`.

## Index Contract

Use indexes in this order:

1. `manifest.json`: project entrypoint and index locations.
2. `module-map.json`: module-level lookup and candidate components.
3. `route-index.json`: frontend page, menu, and route lookup when present.
4. `api-index.json`: endpoint and request-path lookup.
5. `component-index.json`: component/class lookup by stable `component_id`.
6. `module-tree.json`: project/module/component-group hierarchy.
7. `doc-plan.json`: executable A2A-friendly task graph.
8. Root `WikiLab/_registry.json`: cross-project discovery.

Do not feed large indexes wholesale to a model. Search them first with `rg`, `Select-String`, or a JSON parser, then read only the matching entries.

## A2A Task Plan

`doc-plan.json` decomposes documentation work into bounded tasks. Each task contains:

- `id`, `kind`, `depends_on`, and `status`
- `inputs.machine_indexes`, `inputs.component_ids`, and `inputs.source_evidence`
- `outputs.wiki_page`
- `allowed_writes`
- `a2a.completion_schema`

When delegating to a cheaper executor, hand off exactly one ready task plus the referenced files. The planner should review the executor output against evidence before accepting dependent tasks.

## Documentation Workflow

1. Decide or confirm the WikiLab root before the first scan.
2. Run the deterministic scanner.
3. Read `WikiLab/index.md` or `_registry.json` when multiple project Wikis exist.
4. Read the target project's `manifest.json` and `module-map.json`.
5. For route/API/component-specific tasks, search the relevant index instead of loading all indexes.
6. Process leaf component-group tasks before module rollups.
7. Process project overview, architecture, concepts, and index pages last.
8. Keep module pages concise and evidence-backed.

## Current Scanner Notes

- Backend scanning recognizes Spring MVC mapping annotations and custom annotations ending in `Mapping`.
- Backend scanning resolves common Java string constants such as `ApiPath.X` into concrete `/api/...` paths when possible.
- Cross-project frontend-to-backend chains are not inferred without explicit service mappings, logs, gateway config, or source review.
- Large `component-index.json` files should be searched or split before being shown to a model.
- Both scanners maintain `WikiLab/_registry.json` and `WikiLab/index.md` for multi-project discovery.
- Both scanners create `.wikibuild-scan.lock` and `scan-progress.jsonl` in the project Wiki directory during a scan.
- Both scanners abort after `--max-runtime-seconds` by default and skip source files larger than `--max-file-size-bytes`.

## Safety Table

| Allowed | Forbidden |
| --- | --- |
| Read `pom.xml`, `package.json`, `.java`, `.vue`, `.js`, `.ts` | Modify business source/config |
| Run scanner scripts | Run `mvn`, `gradle`, `npm`, `pnpm`, `yarn`, deployment commands |
| Write under the WikiLab output directory | Write temporary files into the project source tree |
| Write `.wikibuild.json` only with explicit approval | Create project pointer files by default |
| Keep scanner lock/runtime guards enabled | Spawn unmanaged background workers |
| Search JSON indexes before source | Treat scanner facts as full business truth |
