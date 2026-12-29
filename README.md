# lewing/agent-plugins

![plugins](https://img.shields.io/badge/plugins-7-blue) ![skills](https://img.shields.io/badge/skills-18-green) ![agents](https://img.shields.io/badge/agents-4-purple) ![MCP servers](https://img.shields.io/badge/MCP_servers-4-yellow) ![LSP servers](https://img.shields.io/badge/LSP_servers-1-orange)

![GitHub Copilot](https://img.shields.io/badge/GitHub_Copilot-compatible-black?logo=github) ![Claude Code](https://img.shields.io/badge/Claude_Code-compatible-cc785c?logo=anthropic)

Public skills by @lewing — CI analysis, code review, trusted publishing

A **plugin marketplace** for [Copilot Agent Skills](https://docs.github.com/en/copilot/concepts/agents/about-agent-skills). Install plugins to get skills and MCP server configs automatically.

## Installation

### Claude Code

```
/plugin marketplace add lewing/agent-plugins
/plugin   # → go to Discover tab
/plugin install <plugin-name>@lewing-public
/plugin update <plugin-name>@lewing-public
```

### GitHub Copilot CLI

Via marketplace:
```
/plugin marketplace add lewing/agent-plugins
/plugin marketplace browse lewing-public
/plugin install <plugin-name>@lewing-public
/plugin update <plugin-name>@lewing-public
/plugin list
```

Or install directly from GitHub:
```
/plugin install lewing/agent-plugins:plugins/<plugin-name>
```

List and manage installed skills:
```
/skills list
/skills        # toggle on/off with arrow keys + spacebar
/skills reload # pick up newly added skills
```

### VS Code / VS Code Insiders (Preview)

> **Note:** VS Code plugin support is a preview feature. You may need to enable it first.

```jsonc
// settings.json
{
  "chat.plugins.enabled": true,
  "chat.plugins.marketplaces": ["lewing/agent-plugins"]
}

```

Once configured, type `/plugins` in Copilot Chat to browse and install plugins from the marketplace.

## Uninstall

```
# Copilot CLI / Claude Code
/plugin uninstall <plugin-name>@lewing-public

# VS Code — remove the entry from chat.plugins.marketplaces in settings.json
```

## CLI Tool

This repo includes a standalone CLI for managing installed skills, agents, and MCP configs outside of the editor plugin commands.

```powershell
# Requires .NET 10 SDK
dotnet scripts/plugin-cli.cs -- all list      # see what's installed
dotnet scripts/plugin-cli.cs -- all install    # install everything
dotnet scripts/plugin-cli.cs -- skills diff    # compare repo vs installed
dotnet scripts/plugin-cli.cs -- all install --exact  # full sync
```

Run `dotnet scripts/plugin-cli.cs -- --help` for all commands and options.

## Available Plugins

### [dotnet-dnceng](plugins/dotnet-dnceng/)

Skills for .NET engineering infrastructure: CI/CD analysis, VMR codeflow, and build pipeline workflows

| Skill | References |
|-------|------------|
| [ci-analysis](plugins/dotnet-dnceng/skills/ci-analysis/SKILL.md) | [analysis-workflow](plugins/dotnet-dnceng/skills/ci-analysis/references/analysis-workflow.md), [azdo-helix-reference](plugins/dotnet-dnceng/skills/ci-analysis/references/azdo-helix-reference.md), [azure-cli](plugins/dotnet-dnceng/skills/ci-analysis/references/azure-cli.md), [build-progression-analysis](plugins/dotnet-dnceng/skills/ci-analysis/references/build-progression-analysis.md), [delegation-patterns](plugins/dotnet-dnceng/skills/ci-analysis/references/delegation-patterns.md), [failure-interpretation](plugins/dotnet-dnceng/skills/ci-analysis/references/failure-interpretation.md), [helix-artifacts](plugins/dotnet-dnceng/skills/ci-analysis/references/helix-artifacts.md), [kbe-issue-creation](plugins/dotnet-dnceng/skills/ci-analysis/references/kbe-issue-creation.md), [manual-investigation](plugins/dotnet-dnceng/skills/ci-analysis/references/manual-investigation.md), [recommendation-generation](plugins/dotnet-dnceng/skills/ci-analysis/references/recommendation-generation.md), [script-modes](plugins/dotnet-dnceng/skills/ci-analysis/references/script-modes.md), [sql-tracking](plugins/dotnet-dnceng/skills/ci-analysis/references/sql-tracking.md) |
| [flow-analysis](plugins/dotnet-dnceng/skills/flow-analysis/SKILL.md) | [vmr-build-topology](plugins/dotnet-dnceng/skills/flow-analysis/references/vmr-build-topology.md), [vmr-codeflow-reference](plugins/dotnet-dnceng/skills/flow-analysis/references/vmr-codeflow-reference.md) |
| [flow-tracing](plugins/dotnet-dnceng/skills/flow-tracing/SKILL.md) | [azdo-pipelines](plugins/dotnet-dnceng/skills/flow-tracing/references/azdo-pipelines.md), [internal-vmr](plugins/dotnet-dnceng/skills/flow-tracing/references/internal-vmr.md), [sdk-version-format](plugins/dotnet-dnceng/skills/flow-tracing/references/sdk-version-format.md), [servicing-topology](plugins/dotnet-dnceng/skills/flow-tracing/references/servicing-topology.md) |
| [maestro-cli](plugins/dotnet-dnceng/skills/maestro-cli/SKILL.md) |  |

### [dotnet-performance](plugins/dotnet-performance/)

Performance benchmarking and micro-benchmark skills for .NET, with an agent-driven ADX visualization canvas

| Skill | References |
|-------|------------|
| [perf-autofiler-triage](plugins/dotnet-performance/skills/perf-autofiler-triage/SKILL.md) | [artifacts](plugins/dotnet-performance/skills/perf-autofiler-triage/references/artifacts.md), [case-studies](plugins/dotnet-performance/skills/perf-autofiler-triage/references/case-studies.md), [kql-templates](plugins/dotnet-performance/skills/perf-autofiler-triage/references/kql-templates.md), [legacy-mono-wasm](plugins/dotnet-performance/skills/perf-autofiler-triage/references/legacy-mono-wasm.md) |
| [perf-lab-probe](plugins/dotnet-performance/skills/perf-lab-probe/SKILL.md) | [probe-recipes](plugins/dotnet-performance/skills/perf-lab-probe/references/probe-recipes.md) |
| [performance-benchmark](plugins/dotnet-performance/skills/performance-benchmark/SKILL.md) |  |
| [runtime-performance](plugins/dotnet-performance/skills/runtime-performance/SKILL.md) |  |
| [wasm-binary-analysis](plugins/dotnet-performance/skills/wasm-binary-analysis/SKILL.md) |  |
| [wasm-r2r-local-repro](plugins/dotnet-performance/skills/wasm-r2r-local-repro/SKILL.md) | [lab-faithful-setups](plugins/dotnet-performance/skills/wasm-r2r-local-repro/references/lab-faithful-setups.md) |
| [wasm-size](plugins/dotnet-performance/skills/wasm-size/SKILL.md) |  |

**Agents:** [WasmPerfInvestigator.agent](plugins/dotnet-performance/agents/WasmPerfInvestigator.agent.md)

### [framework-versioning](plugins/framework-versioning/)

Skills and agents for .NET major version bumps: TFM updates, workload manifest creation, and version property management

| Skill | References |
|-------|------------|
| [target-new-framework](plugins/framework-versioning/skills/target-new-framework/SKILL.md) | [version-bump-instructions](plugins/framework-versioning/skills/target-new-framework/references/version-bump-instructions.md), [workload-manifest-patterns](plugins/framework-versioning/skills/target-new-framework/references/workload-manifest-patterns.md), [workload-version-bump-instructions](plugins/framework-versioning/skills/target-new-framework/references/workload-version-bump-instructions.md) |

**Agents:** [framework-versioning.agent](plugins/framework-versioning/agents/framework-versioning.agent.md)

### [skill-trainer](plugins/skill-trainer/)

Skills for building, testing, and training Copilot CLI skills — patterns, anti-patterns, eval methodology

| Skill | References |
|-------|------------|
| [mcp-server-design](plugins/skill-trainer/skills/mcp-server-design/SKILL.md) | [agent-integration-patterns](plugins/skill-trainer/skills/mcp-server-design/references/agent-integration-patterns.md), [industry-alignment](plugins/skill-trainer/skills/mcp-server-design/references/industry-alignment.md), [knowledge-tool-design](plugins/skill-trainer/skills/mcp-server-design/references/knowledge-tool-design.md), [mcp-structured-content](plugins/skill-trainer/skills/mcp-server-design/references/mcp-structured-content.md), [mcp-tool-routing-copy](plugins/skill-trainer/skills/mcp-server-design/references/mcp-tool-routing-copy.md), [mcp-wire-format-trim](plugins/skill-trainer/skills/mcp-server-design/references/mcp-wire-format-trim.md), [server-comparisons](plugins/skill-trainer/skills/mcp-server-design/references/server-comparisons.md), [tool-description-patterns](plugins/skill-trainer/skills/mcp-server-design/references/tool-description-patterns.md), [tool-naming-conventions](plugins/skill-trainer/skills/mcp-server-design/references/tool-naming-conventions.md), [validation-methodology](plugins/skill-trainer/skills/mcp-server-design/references/validation-methodology.md) |
| [skill-builder](plugins/skill-trainer/skills/skill-builder/SKILL.md) | [agent-conventions](plugins/skill-trainer/skills/skill-builder/references/agent-conventions.md), [anti-patterns](plugins/skill-trainer/skills/skill-builder/references/anti-patterns.md), [skill-lifecycle](plugins/skill-trainer/skills/skill-builder/references/skill-lifecycle.md), [skill-patterns](plugins/skill-trainer/skills/skill-builder/references/skill-patterns.md), [testing-patterns](plugins/skill-trainer/skills/skill-builder/references/testing-patterns.md) |
| [skill-trainer-knowledge](plugins/skill-trainer/skills/skill-trainer-knowledge/SKILL.md) | [eval-integration](plugins/skill-trainer/skills/skill-trainer-knowledge/references/eval-integration.md), [skill-builder-knowledge](plugins/skill-trainer/skills/skill-trainer-knowledge/references/skill-builder-knowledge.md), [training-methodology](plugins/skill-trainer/skills/skill-trainer-knowledge/references/training-methodology.md) |

**Agents:** [skill-researcher.agent](plugins/skill-trainer/agents/skill-researcher.agent.md), [skill-trainer.agent](plugins/skill-trainer/agents/skill-trainer.agent.md)

### [mcp-tooling](plugins/mcp-tooling/)

Tools for MCP server authors: context-cost auditing, tool-surface measurement, and reduction-lever guidance

| Skill | References |
|-------|------------|
| [mcp-context-audit](plugins/mcp-tooling/skills/mcp-context-audit/SKILL.md) | [baseline-comparison](plugins/mcp-tooling/skills/mcp-context-audit/references/baseline-comparison.md), [methodology](plugins/mcp-tooling/skills/mcp-context-audit/references/methodology.md), [reduction-levers](plugins/mcp-tooling/skills/mcp-context-audit/references/reduction-levers.md) |

### [roslyn-lsp](plugins/roslyn-lsp/)

Roslyn C# language server for code intelligence in Copilot CLI

**LSP Servers:** csharp

### [lewing](plugins/lewing/)

Personal skills by @lewing — stealth Squad setup, NuGet trusted publishing

| Skill | References |
|-------|------------|
| [nuget-trusted-publishing](plugins/lewing/skills/nuget-trusted-publishing/SKILL.md) | [package-types](plugins/lewing/skills/nuget-trusted-publishing/references/package-types.md), [publish-workflow](plugins/lewing/skills/nuget-trusted-publishing/references/publish-workflow.md) |
| [stealth-squad](plugins/lewing/skills/stealth-squad/SKILL.md) |  |
