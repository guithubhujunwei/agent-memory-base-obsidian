# DeepSeek Harness — ⚠️ MCP 支持待核实
# DeepSeek Harness 处于 developer preview，文档提及接受 MCP 来源的 schema
# 但未见明确的 mcp_servers 配置字段或接入指南
#
# 替代方案（已确认可行）：
#   DeepSeek API 可作为后端模型直接接入 Claude Code / OpenCode，
#   即用 Claude Code 或 OpenCode 的壳 + DeepSeek 模型 + 本记忆系统的 MCP。
#   这样无需等 DeepSeek Harness 原生支持 MCP。
#
# 参考: https://deepseek-harness.github.io/deepseek-harness/
#        https://api-docs.deepseek.com/ (Agent Integrations Guide)
