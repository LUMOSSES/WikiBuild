# WikiBuild

WikiBuild is a lightweight Codex/Claude Code skill for building a local WikiLab knowledge layer for large codebases.

It is inspired by CodeWiki-style structured documentation, but it is not a full CodeWiki replacement. WikiBuild focuses on a smaller workflow:

- Run deterministic scanners locally.
- Generate machine-readable project indexes.
- Generate evidence-first Markdown entry pages from scanner facts.
- Use those indexes to reduce LLM context cost.
- Split documentation work into A2A-friendly task plans.
- Let a strong planner model review work while cheaper executor models handle bounded tasks.

## 中文快速说明

WikiBuild 是一个轻量级项目知识库 skill，用来扫描 Maven/Spring Boot 后端项目和 Vue/Spark 前端项目，生成 `manifest.json`、`module-map.json`、`api-index.json`、`route-index.json`、`component-index.json`、`doc-plan.json` 等机器索引和入口文档，核心目标是降低大项目反复读源码带来的上下文开销。

首次扫描前建议先确认 WikiLab 根目录，例如：

```powershell
D:\WikiLab
D:\LocalWikiLab
```

默认不要把生成的 Wiki 放进业务仓库，避免污染项目或误提交内部结构。多个项目可以统一放在同一个 WikiLab 根目录下，由根目录的 `index.md` 和 `_registry.json` 管理。

更详细的中文使用说明见 [references/quickstart.zh-CN.md](references/quickstart.zh-CN.md)。

## Supported Repositories

Current scanners are intentionally lightweight and dependency-free:

- Maven/Spring Boot multi-module backend repositories.
- Vue/Spark frontend repositories.

Other project types may still be scanned partially, but results should be treated as orientation only.

## What It Generates

For each project, WikiBuild writes a WikiLab directory:

```text
WikiLab/
  index.md
  _registry.json
  {project}/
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
python scripts/scan_maven_project.py --root /path/to/backend-repo --wiki-root /path/to/WikiLab --mode full --print-summary
```

Frontend:

```bash
python scripts/scan_frontend_project.py --root /path/to/frontend-repo --wiki-root /path/to/WikiLab --mode full --print-summary
```

Incremental update:

```bash
python scripts/scan_maven_project.py --root /path/to/backend-repo --wiki-root /path/to/WikiLab --mode changed-only --print-summary
python scripts/scan_frontend_project.py --root /path/to/frontend-repo --wiki-root /path/to/WikiLab --mode changed-only --print-summary
```

Runtime guard example:

```bash
python scripts/scan_maven_project.py --root /path/to/backend-repo --wiki-root /path/to/WikiLab --max-runtime-seconds 3600 --max-file-size-bytes 1000000 --print-summary
```

Save a confirmed local default WikiLab root:

```bash
python scripts/scan_maven_project.py --root /path/to/backend-repo --wiki-root /path/to/WikiLab --save-wiki-root --mode full --print-summary
```

## Project Config

Copy the example config before adding private local paths:

```bash
cp configs/example-projects.json configs/local-projects.json
```

Then run:

```bash
python scripts/scan_frontend_project.py --project-config configs/local-projects.json --project demo-frontend --mode changed-only --print-summary
python scripts/scan_maven_project.py --project-config configs/local-projects.json --project demo-backend --mode changed-only --print-summary
```

`configs/local*.json` is ignored by git.

## Current Scanner Capabilities

- Backend scanner recognizes Spring MVC mapping annotations and custom annotations that end with `Mapping`, such as `WinPostMapping`.
- Backend scanner resolves common Java string constants such as `ApiPath.X` and `ApiPathConstants.X` into concrete `/api/...` paths when possible.
- Frontend scanner extracts route paths, API request strings, component/page/store/API service roles, imports, and external package hints.
- Both scanners generate lightweight Markdown entry pages under `wiki/modules/` plus project overview/schema pages.
- Both scanners maintain `WikiLab/index.md` and `WikiLab/_registry.json` for multi-project discovery.
- Both scanners use `.wikibuild-scan.lock`, `scan-progress.jsonl`, `--max-runtime-seconds`, and `--max-file-size-bytes` to avoid runaway background scans.
- `--write-project-pointer` can create `.wikibuild.json` in a project root, but only use it after explicit approval because it touches the business repository.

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

If you enable `.wikibuild.json` in a business repository, add it to that repository's `.gitignore` unless the team intentionally wants to version the pointer.
