"""
Playwright MCP Server (MCP SDK v2.0)
为 AI 助手提供浏览器自动化能力（JS 渲染、截图、点击、填表等）

安全说明:
  - playwright_evaluate 工具允许执行任意 JavaScript，这是设计意图（AI 助手需要完整控制权）。
    MCP Server 运行在本地，调用方是受信任的 AI 应用，不存在外部恶意用户场景。
  - URL 导航已限制 http/https 协议，禁止 file:// 等本地协议和私有 IP 地址。
"""
import asyncio
import inspect
import json
import logging
import random
import re
import signal
import sys
import traceback
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    Tool,
    TextContent,
    ListToolsResult,
    CallToolResult,
    CallToolRequestParams,
    ListToolsRequest,
)

from playwright.async_api import async_playwright
from playwright_stealth.stealth import Stealth

# ============================================================
#  日志配置
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s | %(message)s",
    stream=sys.stderr,  # stdio 的 stdout 已被 MCP 协议占用，日志走 stderr
)
logger = logging.getLogger("playwright-mcp")

# ============================================================
#  浏览器状态（asyncio.Lock 保护初始化竞态）
# ============================================================
_browser_lock = asyncio.Lock()
browser = None
context = None
page = None
_playwright = None
_initialized = False  # 标记是否已完成首次初始化

# 持久化用户目录 —— cookie/登录态保存在这里，重启不丢
USER_DATA_DIR = Path(__file__).parent / "browser_profile"
HEADLESS = False  # 有头模式：能看到浏览器窗口，方便手动处理验证码

# ============================================================
#  私有 IP / 危险协议正则
# ============================================================
_PRIVATE_IP_PATTERNS = [
    re.compile(r"^127\.\d+\.\d+\.\d+$"),          # 127.0.0.0/8
    re.compile(r"^10\.\d+\.\d+\.\d+$"),            # 10.0.0.0/8
    re.compile(r"^172\.(1[6-9]|2\d|3[01])\.\d+\.\d+$"),  # 172.16.0.0/12
    re.compile(r"^192\.168\.\d+\.\d+$"),           # 192.168.0.0/16
    re.compile(r"^0\.0\.0\.0$"),
    re.compile(r"^localhost$", re.IGNORECASE),
]
_ALLOWED_PROTOCOLS = {"http", "https"}

# ============================================================
#  MCP Server
# ============================================================
server = Server("playwright-mcp-server")


# ============================================================
#  参数校验工具
# ============================================================

def validate_url(url: str) -> str:
    """校验 URL，返回规范化后的 URL；不合规则抛出 ValueError"""
    if not url or not url.strip():
        raise ValueError("URL 不能为空")
    url = url.strip()

    parsed = urlparse(url)
    if parsed.scheme.lower() not in _ALLOWED_PROTOCOLS:
        raise ValueError(f"不支持的协议 '{parsed.scheme}'，仅允许 http/https")

    hostname = parsed.hostname or ""
    if not hostname:
        raise ValueError("URL 缺少有效主机名")

    for pattern in _PRIVATE_IP_PATTERNS:
        if pattern.match(hostname):
            raise ValueError(f"禁止访问内网地址: {hostname}")

    return url


def validate_selector(selector: str) -> str:
    """校验 CSS 选择器，非空且去首尾空格"""
    if not selector or not selector.strip():
        raise ValueError("CSS 选择器不能为空")
    return selector.strip()


def validate_filename(name: str) -> str:
    """校验文件名，防止路径穿越"""
    if not name or not name.strip():
        name = "screenshot"
    name = name.strip()
    # 移除路径分隔符和危险字符
    safe = re.sub(r'[/\\:*?"<>|]', "_", name)
    if safe != name:
        logger.warning("文件名包含危险字符，已自动替换: '%s' -> '%s'", name, safe)
    # 限制长度
    if len(safe) > 200:
        safe = safe[:200]
    return safe


def filter_kwargs(func, kwargs: dict) -> dict:
    """从 kwargs 中过滤出 func 支持的参数，防止多余参数导致 TypeError"""
    sig = inspect.signature(func)
    valid_names = set(sig.parameters.keys())
    filtered = {k: v for k, v in kwargs.items() if k in valid_names}
    if len(filtered) != len(kwargs):
        extra = set(kwargs.keys()) - valid_names
        logger.warning("忽略多余参数: %s (func=%s)", extra, func.__name__)
    return filtered


# ============================================================
#  浏览器生命周期管理
# ============================================================

async def get_page():
    """惰性初始化并返回可用的 page 对象（asyncio.Lock 防护竞态），
    使用持久化用户目录保存 cookie/登录态。"""
    global browser, context, page, _playwright, _initialized

    async with _browser_lock:
        if _playwright is None:
            logger.info("启动 Playwright...")
            _playwright = await async_playwright().start()
            logger.info("Playwright 已启动")

        if context is None:
            USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
            logger.info("启动 Chromium (headless=%s, profile=%s)...", HEADLESS, USER_DATA_DIR)
            context = await _playwright.chromium.launch_persistent_context(
                user_data_dir=str(USER_DATA_DIR),
                headless=HEADLESS,
                viewport={"width": 1280, "height": 720},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            logger.info("Chromium 已启动")

        if page is None or page.is_closed():
            page = await context.new_page()
            stealth = Stealth()
            await stealth.apply_stealth_async(page)  # 注入反检测脚本
            _initialized = True

    return page


async def random_delay(min_s=1.0, max_s=4.0):
    """随机延迟，模拟人类操作节奏"""
    delay = random.uniform(min_s, max_s)
    await asyncio.sleep(delay)


async def close_browser():
    """关闭浏览器并释放所有资源（幂等，可安全重复调用）"""
    global context, page, _playwright, _initialized

    async with _browser_lock:
        _initialized = False

        try:
            if page:
                logger.info("关闭 page...")
                await page.close()
        except Exception:
            logger.debug("关闭 page 异常（可能已关闭）: %s", traceback.format_exc())
        finally:
            page = None

        try:
            if context:
                logger.info("关闭 context（含浏览器）...")
                await context.close()
        except Exception:
            logger.debug("关闭 context 异常: %s", traceback.format_exc())
        finally:
            context = None

        try:
            if _playwright:
                logger.info("停止 Playwright...")
                await _playwright.stop()
        except Exception:
            logger.debug("停止 Playwright 异常: %s", traceback.format_exc())
        finally:
            _playwright = None

    logger.info("浏览器资源已全部释放")


def _handle_exit():
    """同步退出钩子：调度异步清理"""
    logger.info("收到退出信号，清理资源...")
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 事件循环未运行（不太可能，但兜底）
        return
    loop.create_task(close_browser())


# 注册退出钩子
import atexit
atexit.register(_handle_exit)

# 信号处理（Windows 上 SIGTERM/SIGINT 可用，但 SIGKILL 不可捕获——无解）
def _signal_handler(signum, frame):
    logger.info("收到信号 %s，正在退出...", signum)
    _handle_exit()
    sys.exit(0)

signal.signal(signal.SIGTERM, _signal_handler)
signal.signal(signal.SIGINT, _signal_handler)


# ============================================================
#  工具定义（声明式）
# ============================================================

TOOLS = [
    Tool(
        name="playwright_navigate",
        description="导航到指定 URL（仅支持 http/https，禁止内网地址）",
        inputSchema={
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "要导航的 URL，例如 https://example.com。仅允许 http/https 协议",
                },
                "wait_until": {
                    "type": "string",
                    "enum": ["domcontentloaded", "load", "networkidle"],
                    "description": "等待策略：domcontentloaded=DOM 就绪(默认)，load=全部资源加载完成，networkidle=网络空闲(适合 SPA)",
                },
            },
            "required": ["url"],
        },
    ),
    Tool(
        name="playwright_screenshot",
        description="截取当前页面截图，保存为 PNG",
        inputSchema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "截图文件名（不含扩展名），默认 screenshot。危险字符自动替换",
                },
                "full_page": {
                    "type": "boolean",
                    "description": "是否截取完整页面，默认 true",
                },
            },
        },
    ),
    Tool(
        name="playwright_get_content",
        description="获取当前页面<body>内的文本内容",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
    Tool(
        name="playwright_click",
        description="先等待元素可见，再点击（支持 CSS 选择器）",
        inputSchema={
            "type": "object",
            "properties": {
                "selector": {
                    "type": "string",
                    "description": "CSS 选择器，例如 #login-btn, .submit, button",
                }
            },
            "required": ["selector"],
        },
    ),
    Tool(
        name="playwright_fill",
        description="先等待输入框可见，再填入文本",
        inputSchema={
            "type": "object",
            "properties": {
                "selector": {
                    "type": "string",
                    "description": "CSS 选择器，例如 #username, input[name='email']",
                },
                "text": {
                    "type": "string",
                    "description": "要填入的文本",
                },
            },
            "required": ["selector", "text"],
        },
    ),
    Tool(
        name="playwright_evaluate",
        description="在页面中执行 JavaScript 并返回结果。注意：此工具可执行任意 JS，仅在本地受信任环境中使用",
        inputSchema={
            "type": "object",
            "properties": {
                "script": {
                    "type": "string",
                    "description": "要执行的 JavaScript 代码",
                }
            },
            "required": ["script"],
        },
    ),
    Tool(
        name="playwright_get_html",
        description="获取当前页面的完整 HTML（超长时截断至 10000 字符）",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
    Tool(
        name="playwright_scroll_extract",
        description="处理懒加载页面：反复滚到底部直到没有新内容，然后按选择器提取结构化数据。适用于招聘网站等信息流页面。",
        inputSchema={
            "type": "object",
            "properties": {
                "card_selector": {
                    "type": "string",
                    "description": "信息卡片的 CSS 选择器，例如 .job-card, [class*='job-item']",
                },
                "fields": {
                    "type": "string",
                    "description": "JSON 字符串，定义要提取的字段：{\"字段名\": \"卡片内CSS选择器\"}。例如 {\"title\":\".job-title\",\"salary\":\".salary\",\"company\":\".company-name\"}",
                },
                "wait_ms": {
                    "type": "integer",
                    "description": "每次滚动后的等待毫秒数，默认 2000",
                },
                "max_scrolls": {
                    "type": "integer",
                    "description": "最大滚动次数，防止无限循环，默认 20",
                },
            },
            "required": ["card_selector", "fields"],
        },
    ),
    Tool(
        name="playwright_save_result",
        description="执行 JavaScript 提取数据，并直接将结果保存为 JSON 文件到指定路径（绕过 MCP 传输上限）。",
        inputSchema={
            "type": "object",
            "properties": {
                "script": {
                    "type": "string",
                    "description": "要执行的 JavaScript 代码，返回的数据将被保存为 JSON",
                },
                "filepath": {
                    "type": "string",
                    "description": "保存路径，绝对路径，例如 E:/data/jobs.json",
                },
            },
            "required": ["script", "filepath"],
        },
    ),
    Tool(
        name="playwright_close",
        description="关闭浏览器并释放所有资源",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
]

# 工具名 → 处理函数映射
TOOL_HANDLERS = {}


# ============================================================
#  工具处理函数
# ============================================================

async def handle_navigate(url: str, wait_until: str = "domcontentloaded") -> str:
    url = validate_url(url)
    p = await get_page()
    # 等待策略校验
    allowed_wait = {"domcontentloaded", "load", "networkidle"}
    if wait_until not in allowed_wait:
        wait_until = "domcontentloaded"

    try:
        logger.info("导航到: %s (wait_until=%s)", url, wait_until)
        await p.goto(url, wait_until=wait_until, timeout=30000)
        await random_delay()
        title = await p.title()
        logger.info("导航完成: %s", title)
        return f"✅ 已导航到: {url}\n📄 页面标题: {title}"
    except Exception as e:
        logger.error("导航失败: %s\n%s", url, traceback.format_exc())
        return f"❌ 导航失败: {e}"


async def handle_screenshot(name: str = "screenshot", full_page: bool = True) -> str:
    p = await get_page()
    safe_name = validate_filename(name)
    save_dir = Path(__file__).parent / "screenshots"
    try:
        save_dir.mkdir(exist_ok=True, parents=True)
    except PermissionError as e:
        logger.error("无法创建截图目录: %s", save_dir)
        return f"❌ 无法创建截图目录: {save_dir} (权限不足)"
    except OSError as e:
        logger.error("创建截图目录失败: %s", e)
        return f"❌ 创建截图目录失败: {e}"

    filepath = save_dir / f"{safe_name}.png"
    try:
        await p.screenshot(path=str(filepath), full_page=full_page)
        logger.info("截图已保存: %s", filepath)
        return f"✅ 截图已保存: {filepath}"
    except Exception as e:
        logger.error("截图失败: %s\n%s", filepath, traceback.format_exc())
        return f"❌ 截图失败: {e}"


async def handle_get_content() -> str:
    p = await get_page()
    try:
        text = await p.inner_text("body")
        if len(text) > 5000:
            text = text[:5000] + "\n\n... (内容过长，已截断，显示前5000字符)"
        return text
    except Exception as e:
        logger.error("获取内容失败: %s", traceback.format_exc())
        return f"❌ 获取内容失败: {e}"


async def handle_click(selector: str) -> str:
    selector = validate_selector(selector)
    p = await get_page()
    try:
        logger.info("点击元素: %s", selector)
        await p.wait_for_selector(selector, state="visible", timeout=10000)
        await p.click(selector, timeout=10000)
        await random_delay()
        return f"✅ 已点击: {selector}"
    except Exception as e:
        logger.error("点击失败: selector=%s\n%s", selector, traceback.format_exc())
        return f"❌ 点击失败: {e}"


async def handle_fill(selector: str, text: str) -> str:
    selector = validate_selector(selector)
    if not isinstance(text, str):
        text = str(text)
    p = await get_page()
    try:
        logger.info("填入文本: selector=%s text=%s", selector, text[:50])
        await p.wait_for_selector(selector, state="visible", timeout=10000)
        await p.fill(selector, text, timeout=10000)
        await random_delay()
        return f"✅ 已在 {selector} 填入: {text}"
    except Exception as e:
        logger.error("填写失败: selector=%s\n%s", selector, traceback.format_exc())
        return f"❌ 填写失败: {e}"


async def handle_evaluate(script: str) -> str:
    p = await get_page()
    logger.info("执行 JS: %.100s...", script.strip())
    try:
        result = await p.evaluate(script)
        return f"✅ 执行结果: {json.dumps(result, ensure_ascii=False, default=str)}"
    except Exception as e:
        logger.error("JS 执行失败:\n%s", traceback.format_exc())
        return f"❌ 执行失败: {e}"


async def handle_get_html() -> str:
    p = await get_page()
    try:
        html = await p.content()
        if len(html) > 10000:
            html = html[:10000] + "\n\n... (HTML 过长，已截断)"
        return html
    except Exception as e:
        logger.error("获取 HTML 失败: %s", traceback.format_exc())
        return f"❌ 获取 HTML 失败: {e}"


async def handle_scroll_extract(card_selector: str, fields: str, wait_ms: int = 2000, max_scrolls: int = 20) -> str:
    """处理懒加载 + 提取结构化数据"""
    p = await get_page()

    # 解析 fields JSON
    try:
        field_map = json.loads(fields)
    except json.JSONDecodeError as e:
        return f"❌ fields 参数 JSON 解析失败: {e}"

    # 第 1 步：滚动触底直到加载完毕
    logger.info("开始滚动加载 (max_scrolls=%d, wait_ms=%d)...", max_scrolls, wait_ms)
    scroll_result = await p.evaluate(f"""
        (async () => {{
            let lastHeight = 0;
            let scrollCount = 0;
            const maxScrolls = {max_scrolls};
            const waitMs = {wait_ms};

            while (scrollCount < maxScrolls) {{
                window.scrollTo(0, document.body.scrollHeight);
                await new Promise(r => setTimeout(r, waitMs));
                const newHeight = document.body.scrollHeight;
                if (newHeight === lastHeight) break;
                lastHeight = newHeight;
                scrollCount++;
            }}
            return {{ scrolls: scrollCount, height: lastHeight }};
        }})()
    """)
    logger.info("滚动完成: %s", scroll_result)

    # 第 2 步：等待滚动后的渲染稳定
    await random_delay()

    # 第 3 步：提取数据
    extract_js = f"""
        (() => {{
            const cards = document.querySelectorAll({json.dumps(card_selector)});
            const fields = {json.dumps(field_map)};
            return Array.from(cards).map(card => {{
                const item = {{}};
                for (const [key, sel] of Object.entries(fields)) {{
                    const el = card.querySelector(sel);
                    item[key] = el ? el.innerText.trim() : '';
                }}
                return item;
            }});
        }})()
    """
    try:
        result = await p.evaluate(extract_js)
        logger.info("提取到 %d 条数据", len(result) if isinstance(result, list) else 0)
        return json.dumps({
            "count": len(result) if isinstance(result, list) else 0,
            "scroll_info": scroll_result,
            "data": result,
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error("滚动提取失败: %s", traceback.format_exc())
        return f"❌ 提取失败: {e}"


async def handle_save_result(script: str, filepath: str) -> str:
    """执行 JS 提取数据，直接写到磁盘"""
    p = await get_page()
    try:
        result = await p.evaluate(script)
        outpath = Path(filepath)
        outpath.parent.mkdir(parents=True, exist_ok=True)
        with open(outpath, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        count = len(result) if isinstance(result, list) else "?"
        logger.info("已保存 %s 条数据到 %s", count, outpath)
        return f"✅ 已保存 {count} 条数据到: {outpath}"
    except Exception as e:
        logger.error("保存失败: %s", traceback.format_exc())
        return f"❌ 保存失败: {e}"




async def handle_close() -> str:
    logger.info("客户端请求关闭浏览器")
    await close_browser()
    return "✅ 浏览器已关闭并释放资源"


TOOL_HANDLERS.update({
    "playwright_navigate": handle_navigate,
    "playwright_screenshot": handle_screenshot,
    "playwright_get_content": handle_get_content,
    "playwright_click": handle_click,
    "playwright_fill": handle_fill,
    "playwright_evaluate": handle_evaluate,
    "playwright_scroll_extract": handle_scroll_extract,
    "playwright_save_result": handle_save_result,
    "playwright_get_html": handle_get_html,
    "playwright_close": handle_close,
})


# ============================================================
#  MCP 请求处理器（v2.0 风格）
# ============================================================

async def handle_list_tools(ctx, request: ListToolsRequest) -> ListToolsResult:
    """处理 tools/list 请求"""
    return ListToolsResult(tools=TOOLS)


async def handle_call_tool(ctx, params: CallToolRequestParams) -> CallToolResult:
    """处理 tools/call 请求（含参数过滤、异常日志）"""
    name = params.name
    arguments = params.arguments or {}

    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        logger.warning("收到未知工具请求: %s", name)
        return CallToolResult(
            content=[TextContent(type="text", text=f"❌ 未知工具: {name}")],
            isError=True,
        )

    # 过滤多余参数，防止 **arguments 解包 TypeError
    filtered_args = filter_kwargs(handler, arguments)

    logger.info("调用工具: %s (args=%s)", name, {k: str(v)[:80] for k, v in filtered_args.items()})

    try:
        result_text = await handler(**filtered_args)
        return CallToolResult(
            content=[TextContent(type="text", text=result_text)],
        )
    except Exception as e:
        logger.error("工具 '%s' 执行异常:\n%s", name, traceback.format_exc())
        return CallToolResult(
            content=[TextContent(type="text", text=f"❌ 工具执行出错: {e}")],
            isError=True,
        )


# ---------- 注册处理器 ----------
server.add_request_handler("tools/list", ListToolsRequest, handle_list_tools)
server.add_request_handler("tools/call", CallToolRequestParams, handle_call_tool)


# ============================================================
#  主入口
# ============================================================

async def main():
    logger.info("Playwright MCP Server 启动中...")
    init_opts = server.create_initialization_options()
    async with stdio_server() as (read_stream, write_stream):
        logger.info("stdio 通道已就绪，等待请求...")
        try:
            await server.run(read_stream, write_stream, init_opts)
        except asyncio.CancelledError:
            logger.info("server.run 被取消")
        finally:
            logger.info("Server 关闭，清理资源...")
            await close_browser()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("收到键盘中断")
    except Exception:
        logger.critical("致命错误:\n%s", traceback.format_exc())
        sys.exit(1)