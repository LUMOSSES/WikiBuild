# WikiBuild 中文使用指南

这份文档写给使用 `build-wiki` 的同事、Codex、Claude Code、WorkBuddy 或其他 agent。目标是用机器索引压缩项目理解成本，快速定位模块、API、路由、组件和变更影响，并避免污染业务仓库。

## 适用场景

- 大项目反复让模型读源码导致上下文成本过高。
- 需求开发或缺陷排查前，需要快速定位模块、API、路由、组件和候选源码。
- 维护者想给多个项目生成统一入口的 WikiLab。
- 做影响分析、架构梳理、跨模块定位或项目知识沉淀。
- Planner/Executor 模式下，希望强模型规划，便宜模型按任务执行扫描和文档补全。

## 安装位置

把整个 `build-wiki` 仓库放到 agent 能识别的 skill 目录。

Codex:

```powershell
Copy-Item -Recurse -Force . "$env:USERPROFILE\.codex\skills\build-wiki"
```

Claude Code:

```powershell
Copy-Item -Recurse -Force . "$env:USERPROFILE\.claude\skills\build-wiki"
```

公司 Skill 平台或 WorkBuddy 如果按仓库识别 skill，仓库名应为 `build-wiki`，并且根目录必须有 `SKILL.md`。

## 第一次扫描前先问用户

如果用户没有明确指定 Wiki 位置，agent 应先问：

```text
你希望 WikiLab 知识库放在哪个位置？
建议放在业务仓库外，例如 D:\WikiLab 或 D:\LocalWikiLab。
是否要把这个位置保存为以后默认的 WikiLab 根目录？
```

不要默认写进业务项目内部。这样可以避免生成文件污染仓库或被误提交。

## 输出位置规则

脚本按以下优先级决定输出位置：

1. `--wiki-dir`：直接指定某个项目 Wiki 的完整目录。
2. `--wiki-root`：指定统一 WikiLab 根目录，项目输出到 `<wiki-root>/<project-name>`。
3. `configs/local-projects.json` 中的 `wiki_dir` 或 `wiki_root`。
4. 环境变量 `WIKILAB_HOME`。
5. 本机配置 `~/.wikibuild/config.json` 里的 `wiki_root`。
6. 安全默认值：`<项目父目录>/WikiLab/<project-name>`。

推荐普通用户使用 `--wiki-root`，不要直接使用项目内目录。

## 后端项目扫描

```powershell
python scripts\scan_maven_project.py `
  --root D:\work\demo-backend `
  --wiki-root D:\WikiLab `
  --mode full `
  --print-summary
```

保存这个 Wiki 根目录为以后默认值：

```powershell
python scripts\scan_maven_project.py `
  --root D:\work\demo-backend `
  --wiki-root D:\WikiLab `
  --save-wiki-root `
  --mode full `
  --print-summary
```

以后可以少传 `--wiki-root`：

```powershell
python scripts\scan_maven_project.py --root D:\work\demo-backend --mode changed-only --print-summary
```

## 前端项目扫描

```powershell
python scripts\scan_frontend_project.py `
  --root D:\work\demo-frontend `
  --wiki-root D:\WikiLab `
  --mode full `
  --print-summary
```

增量更新：

```powershell
python scripts\scan_frontend_project.py `
  --root D:\work\demo-frontend `
  --wiki-root D:\WikiLab `
  --mode changed-only `
  --print-summary
```

## 运行防护

扫描器默认启用以下防护：

- `.wikibuild-scan.lock`：同一个项目 Wiki 目录只允许一个扫描进程。
- `scan-progress.jsonl`：记录 started、configured、module-scanned、completed、timeout 等进度事件。
- `--max-runtime-seconds 3600`：默认 60 分钟超时退出，避免后台空转。
- `--max-file-size-bytes 1000000`：默认跳过超大源码文件，避免异常文件拖慢扫描。

示例：

```powershell
python scripts\scan_maven_project.py `
  --root D:\work\demo-backend `
  --wiki-root D:\WikiLab `
  --max-runtime-seconds 3600 `
  --max-file-size-bytes 1000000 `
  --print-summary
```

如果看到锁文件但确认没有扫描进程在运行，可以删除该项目 Wiki 目录下的 `.wikibuild-scan.lock` 后重试。

## 多项目统一管理

如果多个项目都使用同一个 `--wiki-root D:\WikiLab`，目录会变成：

```text
D:\WikiLab\
  index.md
  _registry.json
  demo-backend\
  demo-frontend\
```

`_registry.json` 是机器入口，记录每个项目的源码位置、Wiki 位置、manifest、最后扫描时间、模块数量等。

`index.md` 是人和 agent 的统一入口。新会话不知道 Wiki 在哪时，优先看这个文件。

## 可选项目指针

默认不在业务项目里写任何文件。

如果团队明确希望项目内有一个指针，方便 agent 自动发现 Wiki，可以加：

```powershell
--write-project-pointer
```

这会在项目根目录生成：

```text
.wikibuild.json
```

它只记录 Wiki 位置和 manifest 位置。除非团队决定共享，否则建议加入业务项目 `.gitignore`。

## 给 Agent 的推荐流程

1. 判断项目类型：有 `pom.xml` 用后端扫描器，有 `package.json` 用前端扫描器。
2. 如果没有明确 Wiki 位置，先问用户 WikiLab 根目录放哪。
3. 用户确认后，第一次扫描使用 `--wiki-root`，需要复用默认位置时加 `--save-wiki-root`。
4. 不要额外用 `python -` 或自写 worker 包一层并行扫描，除非用户明确要求。
5. 扫描后先读 WikiLab 根目录的 `_registry.json` 或 `index.md`。
6. 进入具体项目后，先读 `manifest.json` 和 `module-map.json`。
7. 查页面用 `route-index.json`，查接口用 `api-index.json`，查类/组件用 `component-index.json`。
8. 不要整本 JSON 全文塞给模型，先搜索关键词，再读命中的条目。

## 常见问题

`README.md` 和 `SKILL.md` 是英文，中文模型能用吗？

可以。`SKILL.md` 已经用中文开头描述，并包含中文触发词和中文使用指南引用。需要给国内模型或同事讲清楚流程时，读取本文件。

Wiki 会污染业务仓库吗？

默认不会。只要不把 `--wiki-dir` 指到项目内部，也不启用 `--write-project-pointer`，生成内容都在项目外的 WikiLab 目录。

多个项目会散落吗？

使用同一个 `--wiki-root` 就不会散落。所有项目都会登记到同一个 `_registry.json`。

WorkBuddy 需要额外配置吗？

如果平台只按仓库名和 `SKILL.md` 识别 skill，目前不需要。若平台要求额外的 `config`、`tools` 或 manifest，再按平台规范增加适配文件。
