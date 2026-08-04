---
name: build-wiki
description: "Build or incrementally update a lightweight WikiLab knowledge base for large Maven/Spring Boot backend projects and Vue/Spark frontend projects. Use when generating project docs, onboarding docs, module maps, architecture docs, or machine-readable indexes for reducing LLM context cost. Produces manifest/module/component/API/route/doc-plan indexes and A2A-friendly documentation tasks."
---

# Build Wiki

Build a lightweight WikiLab knowledge base for a backend or frontend repository. The goal is not long-form documentation. The goal is a compact project memory layer that later agents can search before reading source code.

## Hard Rules

1. Do not modify business source or project configuration files.
2. Do not run build, publish, package install, migration, or deployment commands.
3. Write generated documentation only under the selected WikiLab directory.
4. Treat scanner output as facts, not business conclusions.
5. Verify important claims against source before editing code or making strong statements.

## Project Types

- Maven/Spring Boot backend: use `scripts/scan_maven_project.py`.
- Vue/Spark frontend: use `scripts/scan_frontend_project.py`.
- Other repositories: use the closest scanner only for orientation, and state the limits.

## Output Layout

```text
WikiLab/{project}/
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

The scanners also create `index.md`, `SCHEMA.md`, project overview pages, and evidence-first module entry pages. These pages are navigation aids; they do not replace source verification.

## Scan Commands

Backend:

```bash
python "<skill-dir>/scripts/scan_maven_project.py" --root "<project-root>" --wiki-dir "<wiki-dir>" --mode full --print-summary
```

Frontend:

```bash
python "<skill-dir>/scripts/scan_frontend_project.py" --root "<project-root>" --wiki-dir "<wiki-dir>" --mode full --print-summary
```

Incremental mode:

```bash
python "<skill-dir>/scripts/scan_maven_project.py" --root "<project-root>" --wiki-dir "<wiki-dir>" --mode changed-only --print-summary
python "<skill-dir>/scripts/scan_frontend_project.py" --root "<project-root>" --wiki-dir "<wiki-dir>" --mode changed-only --print-summary
```

Project config example:

```bash
python "<skill-dir>/scripts/scan_frontend_project.py" --project-config "<skill-dir>/configs/example-projects.json" --project demo-frontend --mode changed-only --print-summary
```

For local private paths, copy `configs/example-projects.json` to `configs/local-projects.json`. Do not commit local mapping files.

## Index Contract

Use indexes in this order:

1. `manifest.json`: project entrypoint and index locations.
2. `module-map.json`: module-level lookup and candidate components.
3. `route-index.json`: frontend page, menu, and route lookup when present.
4. `api-index.json`: endpoint and request-path lookup.
5. `component-index.json`: component/class lookup by stable `component_id`.
6. `module-tree.json`: project/module/component-group hierarchy.
7. `doc-plan.json`: executable A2A-friendly task graph.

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

1. Run the deterministic scanner.
2. Read `manifest.json` and `module-map.json`.
3. For route/API/component-specific tasks, search the relevant index instead of loading all indexes.
4. Process leaf component-group tasks before module rollups.
5. Process project overview, architecture, concepts, and index pages last.
6. Keep module pages concise and evidence-backed.

## Current Scanner Notes

- Backend scanning recognizes Spring MVC mapping annotations and custom annotations ending in `Mapping`.
- Backend scanning resolves common Java string constants such as `ApiPath.X` into concrete `/api/...` paths when possible.
- Cross-project frontend-to-backend chains are not inferred without explicit service mappings, logs, gateway config, or source review.
- Large `component-index.json` files should be searched or split before being shown to a model.

## Safety Table

| Allowed | Forbidden |
| --- | --- |
| Read `pom.xml`, `package.json`, `.java`, `.vue`, `.js`, `.ts` | Modify business source/config |
| Run scanner scripts | Run `mvn`, `gradle`, `npm`, `pnpm`, `yarn`, deployment commands |
| Write under the WikiLab output directory | Write temporary files into the project source tree |
| Search JSON indexes before source | Treat scanner facts as full business truth |
