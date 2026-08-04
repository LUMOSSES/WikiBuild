# WikiBuild

WikiBuild is a lightweight Codex/Claude Code skill for building a local WikiLab knowledge layer for large codebases.

It is inspired by CodeWiki-style structured documentation, but it is not a full CodeWiki replacement. WikiBuild focuses on a smaller workflow:

- Run deterministic scanners locally.
- Generate machine-readable project indexes.
- Generate evidence-first Markdown entry pages from scanner facts.
- Use those indexes to reduce LLM context cost.
- Split documentation work into A2A-friendly task plans.
- Let a strong planner model review work while cheaper executor models handle bounded tasks.

## Supported Repositories

Current scanners are intentionally lightweight and dependency-free:

- Maven/Spring Boot multi-module backend repositories.
- Vue/Spark frontend repositories.

Other project types may still be scanned partially, but results should be treated as orientation only.

## What It Generates

For each project, WikiBuild writes a WikiLab directory:

```text
WikiLab/{project}/
  manifest.json
  module-map.json
  module-tree.json
  component-index.json
  api-index.json
  route-index.json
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

The large JSON files are not meant to be pasted into a model wholesale. Search them first, then read only the relevant entries.

## Quick Start

Clone this repository and run a scanner directly.

Backend:

```bash
python scripts/scan_maven_project.py --root /path/to/backend-repo --wiki-dir /path/to/WikiLab/backend-repo --mode full --print-summary
```

Frontend:

```bash
python scripts/scan_frontend_project.py --root /path/to/frontend-repo --wiki-dir /path/to/WikiLab/frontend-repo --mode full --print-summary
```

Incremental update:

```bash
python scripts/scan_maven_project.py --root /path/to/backend-repo --wiki-dir /path/to/WikiLab/backend-repo --mode changed-only --print-summary
python scripts/scan_frontend_project.py --root /path/to/frontend-repo --wiki-dir /path/to/WikiLab/frontend-repo --mode changed-only --print-summary
```

## Project Config

Copy the example config before adding private local paths:

```bash
cp configs/example-projects.json configs/local-projects.json
```

Then run:

```bash
python scripts/scan_frontend_project.py --project-config configs/local-projects.json --project demo-frontend --mode changed-only --print-summary
```

`configs/local*.json` is ignored by git.

## Current Scanner Capabilities

- Backend scanner recognizes Spring MVC mapping annotations and custom annotations that end with `Mapping`, such as `WinPostMapping`.
- Backend scanner resolves common Java string constants such as `ApiPath.X` and `ApiPathConstants.X` into concrete `/api/...` paths when possible.
- Frontend scanner extracts route paths, API request strings, component/page/store/API service roles, imports, and external package hints.
- Both scanners generate lightweight Markdown entry pages under `wiki/modules/` plus project overview/schema pages.

## Install As A Skill

Codex:

```bash
mkdir -p ~/.codex/skills/build-wiki
cp -R ./* ~/.codex/skills/build-wiki/
```

Claude Code:

```bash
mkdir -p ~/.claude/skills/build-wiki
cp -R ./* ~/.claude/skills/build-wiki/
```

On Windows, use the corresponding user profile paths:

```powershell
Copy-Item -Recurse -Force . "$env:USERPROFILE\.codex\skills\build-wiki"
Copy-Item -Recurse -Force . "$env:USERPROFILE\.claude\skills\build-wiki"
```

## Planner/Executor Workflow

WikiBuild's `doc-plan.json` is designed for planner/executor workflows:

1. A stronger planner reads `manifest.json`, searches indexes, and selects one ready task.
2. A cheaper executor receives exactly that task plus the referenced files.
3. The executor writes only the task's allowed outputs.
4. The planner reviews the result against source evidence.

This is useful when a large repository would otherwise force every model call to rediscover the same structure.

## Limitations

- The scanners are heuristic and dependency-free; they do not build a full AST.
- Frontend route/API extraction is best-effort.
- Backend API extraction handles literal mapping paths and common constant references, but unusual dynamic path construction can remain unresolved.
- Cross-project frontend-to-backend call chains require explicit service mappings, logs, gateway config, or source review; WikiBuild does not infer them from nothing.
- Very large `component-index.json` files should be searched or split before model ingestion.
- There is no UI yet.

## Public Safety

Do not commit generated WikiLab directories for private projects. They may contain business structure, API names, and architectural details.

Do not commit `configs/local*.json`; keep local paths and private project names out of public repositories.
