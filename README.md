# Playwright MCP Server

一个基于 [MCP SDK v2.0](https://github.com/modelcontextprotocol/python-sdk) 的浏览器自动化 MCP 服务器，为 AI 助手（Cline / Claude / Trae 等）提供真实的浏览器操作能力。

A browser-automation MCP server built on **MCP SDK v2.0**, giving AI assistants real browser control — navigation, screenshots, clicking, form filling, JS execution and more.

---

## ✨ 功能特性 / Features

| 工具 Tool | 说明 Description |
|-----------|------------------|
| `playwright_navigate` | 导航到指定 URL（仅限 http/https）Navigate to a URL (http/https only) |
| `playwright_screenshot` | 截图并保存为 PNG Take a screenshot as PNG |
| `playwright_get_content` | 获取页面正文文本 Get page body text |
| `playwright_click` | 点击元素（CSS 选择器）Click an element (CSS selector) |
| `playwright_fill` | 填写输入框 Fill an input field |
| `playwright_evaluate` | 在页面中执行 JavaScript Execute arbitrary JS in the page |
| `playwright_get_html` | 获取页面完整 HTML Get full page HTML |
| `playwright_scroll_extract` | 处理懒加载页面，滚动到底并提取结构化数据 Scroll to bottom & extract structured data (for lazy-loaded pages) |
| `playwright_save_result` | 执行 JS 提取数据并保存为 JSON 文件 Run JS to extract data and save as JSON |
| `playwright_close` | 关闭浏览器并释放资源 Close the browser and free resources |

## 🔧 安装 / Installation

```bash
# 依赖 Python 3.10+
pip install mcp playwright
playwright install chromium
```

## ⚙️ 配置到 AI 客户端 / Configuration

以 Cline / Trae 为例，在 MCP 配置中添加 / Add to your MCP client config (e.g. Cline / Trae):

```json
{
  "mcpServers": {
    "playwright": {
      "command": "python",
      "args": ["/path/to/server.py"]
    }
  }
}
```

> 也可使用 `uv` 运行 / Or run with `uv`: `uv run server.py`

## 🔒 安全说明 / Security

- `playwright_evaluate` 允许执行任意 JavaScript —— 这是**设计意图**：AI 助手需要完整控制权。本服务器运行在本地，调用方是受信任的 AI 应用，不存在外部恶意用户场景。
  `playwright_evaluate` runs arbitrary JS **by design** — the AI assistant needs full control. The server runs locally and is only invoked by trusted AI applications.
- URL 导航已限制 `http/https` 协议，禁止 `file://` 等本地协议与私有 IP 地址。
  URL navigation is restricted to `http/https`; local protocols (e.g. `file://`) and private IPs are blocked.
- 浏览器登录态保存在 `browser_profile/`（已被 `.gitignore` 排除，请勿上传）。
  Browser login state lives in `browser_profile/` (excluded by `.gitignore` — do not commit it).

## 📁 目录结构 / Structure

```
.
├── server.py        # MCP 服务器主程序 / MCP server entrypoint
├── test_mcp.py      # 测试脚本 / Tests
├── .gitignore       # 排除敏感文件 / Excludes sensitive files
└── README.md
```
