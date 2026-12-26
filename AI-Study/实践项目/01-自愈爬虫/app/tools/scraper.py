"""
工具文件：agent要调用的工具存储位置
"""
import httpx
from bs4 import BeautifulSoup
import json
from playwright.sync_api import sync_playwright
from pydantic import BaseModel, Field, ValidationError, field_validator

MAX_CACHE_PAGES = 50
MAX_HTML_BYTES = 2 * 1024 * 1024  # 最多缓存 2MB HTML
PAGE_CACHE: dict[str, dict] = {}
_page_seq = 0

def check_url(v: str):
    if not v.startswith(("https://", "http://")):
        raise ValueError("URL 必须以 http:// 或 https:// 开头")
    if "localhost" in v or "127.0.0.1" in v:
        raise ValueError(f"拦截危险内网地址：{v}")
    return v

class FetchHttpArgs(BaseModel):
    url: str = Field(..., description="目标网页的完整 URL，例如 https://example.com")
    timeout: int = Field(default=15, description="请求超时时间（秒），默认 15")
    wait_ms: int = Field(default=15000, description="请求超时时间（毫秒），默认 15000")

    @field_validator("url")
    @classmethod
    def url_check(cls, v):
        return check_url(v)

class DetectAntibotArgs(BaseModel):
    page_id: str = Field(..., description="抓取工具返回的页面缓存 ID，例如 page_1")

class TestSelectorsArgs(BaseModel):
    page_id: str = Field(..., description="抓取工具返回的页面缓存 ID，例如 page_1")
    selectors: dict[str, str] = Field(..., description="根据页面的部分结构写对应的css选择器")


def _save_page(url: str, status_code: int, headers: dict, text: str) -> str:
    global _page_seq
    # ★ 边界 A：超过 50 页自动淘汰最早存入的那一页（Python 3.7+ dict 保持插入顺序）
    if len(PAGE_CACHE) >= MAX_CACHE_PAGES:
        oldest_key = next(iter(PAGE_CACHE))
        PAGE_CACHE.pop(oldest_key, None)
    # ★ 边界 B：超长页面截断保护，防 OOM 和 BeautifulSoup 卡死
    safe_html = text[:MAX_HTML_BYTES]
    _page_seq += 1
    page_id = f"page_{_page_seq}"
    PAGE_CACHE[page_id] = {"url": url, "status_code": status_code, "headers": headers, "html": safe_html}
    return page_id

def fetch_http(args: FetchHttpArgs) -> str:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36"}
    resp = httpx.get(args.url, headers=headers, timeout=args.timeout, follow_redirects=True)
    page_id = _save_page(args.url, resp.status_code, dict(resp.headers), resp.text)

    if resp.status_code in (403, 429, 503):
        return json.dumps({
            "page_id": page_id, "blocked": True, "status_code": resp.status_code,
            "hint": "疑似遇到反爬/盾拦截，请调用 detect_antibot 诊断原因，切勿盲目重复调用 fetch_http",
        }, ensure_ascii=False)

    soup = BeautifulSoup(resp.text, "lxml")
    script_count = len(soup.find_all("script"))
    for tag in soup(["script", "style"]):
        tag.decompose()  # 剔除脚本和样式，看真正渲染出来的可见文字有多少
    visible_text = soup.get_text(" ", strip=True)

    return json.dumps({
        "page_id": page_id,
        "blocked": False,
        "status_code": resp.status_code,
        "html_length": len(resp.text),
        "visible_text_len": len(visible_text),   # ★ JS 空壳页这里会非常小！
        "script_count": script_count,
        "preview": resp.text[:1200],
    }, ensure_ascii=False)

def render_browser(args: FetchHttpArgs) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36"
            )
            resp = page.goto(args.url, wait_until="networkidle", timeout=args.wait_ms)
            html = page.content()  # 拿到 JS 执行完毕后的真实 DOM！
            status = resp.status if resp else 200
            resp_headers = resp.all_headers() if resp else {}
        finally:
            browser.close()

    page_id = _save_page(args.url, status, resp_headers, html)
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style"]):
        tag.decompose()
    visible_text = soup.get_text(" ", strip=True)

    return json.dumps({
        "page_id": page_id,
        "rendered_by": "playwright",
        "status_code": status,
        "html_length": len(html),
        "visible_text_len": len(visible_text),
        "preview": html[:1500],
    }, ensure_ascii=False)

def detect_antibot(args: DetectAntibotArgs) -> str:
    record = PAGE_CACHE.get(args.page_id)
    if not record:
        return f"Error: 找不到 {args.page_id}"
    headers_lower = {k.lower(): v for k, v in record["headers"].items()}
    html_lower = record["html"][:5000].lower()

    signals: list[str] = []
    if "cf-ray" in headers_lower or "cloudflare" in headers_lower.get("server", "").lower() or "turnstile" in html_lower:
        signals.append("Cloudflare 防护/五秒盾")
    if "__jsluid" in str(headers_lower) or "jsl_clearance" in html_lower:
        signals.append("加速乐 JS Cookie 挑战")
    if any(k in html_lower for k in ("geetest", "yidun", "nc_iconfont", "captcha")):
        signals.append("行为验证码（极验/易盾/滑块）")
    if record["status_code"] in (403, 429) and not signals:
        signals.append(f"HTTP {record['status_code']} 访问拒绝/频率限制（UA 或 IP 封禁）")
    if not signals:
        signals.append("未发现明显反爬风控特征（若提取不到数据，极可能是前端 JS 动态渲染或选择器失效）")

    return json.dumps({
        "page_id": args.page_id,
        "status_code": record["status_code"],
        "key_headers": {k: v for k, v in headers_lower.items() if k in ("server", "cf-ray", "retry-after", "content-type")},
        "diagnosis": signals,
    }, ensure_ascii=False)

def test_selectors(args: TestSelectorsArgs) -> str:
    record = PAGE_CACHE.get(args.page_id)
    if not record:
        return f"Error: 找不到 {args.page_id}"
    soup = BeautifulSoup(record["html"], "lxml")

    report: dict[str, dict] = {}
    empty_fields: list[str] = []
    for field_name, css in args.selectors.items():
        els = soup.select(css)
        samples = [el.get_text(strip=True) for el in els[:3] if el.get_text(strip=True)]
        report[field_name] = {"selector": css, "count": len(els), "samples": samples}
        if len(els) == 0:
            empty_fields.append(field_name)

    return json.dumps({
        "page_id": args.page_id,
        "all_passed": len(empty_fields) == 0,
        "empty_fields": empty_fields,   # ★ 只要这里不为空，Agent 就知道哪条规则失效了，需要换渲染或重写选择器！
        "details": report,
        "next_action": (
            "所有字段已验证通过！请立即停止调用任何工具，直接根据 details 里的样本输出最终纯 JSON 报告。"
            if len(empty_fields) == 0
            else f"仍有字段未命中：{empty_fields}，请换选择器或改用 render_browser 重试。"
        ),
    }, ensure_ascii=False)



# ================= 统一工具注册表与安全调度器 =================
# 工具名 -> (给模型看的战术描述, Pydantic 参数类, 执行函数)
TOOL_REGISTRY: dict[str, tuple[str, type[BaseModel], callable]] = {
    "fetch_http": (
        "【首选】用轻量 HTTP 抓取网页并缓存，返回 page_id、可见字数与脚本数。"
        "速度快；若发现 visible_text_len 极小且 script_count 较多（JS 动态渲染页），请改调 render_browser。",
        FetchHttpArgs,
        fetch_http,
    ),
    "render_browser": (
        "用 Playwright 无头浏览器渲染 JS 动态网页并缓存，返回新 page_id。"
        "耗时较长，仅在 fetch_http 拿不到可见正文或选择器提空时使用。",
        FetchHttpArgs,
        render_browser,
    ),
    "detect_antibot": (
        "对已缓存的 page_id 检查响应头与源码特征，诊断是否遭遇 Cloudflare/加速乐/验证码等反爬风控。",
        DetectAntibotArgs,
        detect_antibot,
    ),
    "test_selectors": (
        "按 page_id 对缓存的完整 HTML 批量试跑一组 CSS 选择器，返回各字段命中数、前 3 条样本及失效字段列表。",
        TestSelectorsArgs,
        test_selectors,
    ),
}


def build_openai_tools() -> list[dict]:
    """根据 TOOL_REGISTRY 自动生成传给大模型的 tools 参数列表。"""
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": args_cls.model_json_schema(),
            },
        }
        for name, (desc, args_cls, _) in TOOL_REGISTRY.items()
    ]


def run_tool_safely(tool_name: str, raw_arguments: str) -> str:
    """统一安检门：查表 -> Pydantic 校验 -> 执行 -> 兜住一切异常转字符串返回。"""
    if tool_name not in TOOL_REGISTRY:
        return f"Error: 未知工具 {tool_name}，可用工具：{list(TOOL_REGISTRY.keys())}"

    _, args_cls, func = TOOL_REGISTRY[tool_name]
    try:
        args = args_cls.model_validate_json(raw_arguments)
    except ValidationError as e:
        return f"Error: 参数校验失败，请修正后重试：{e}"

    try:
        return func(args)
    except httpx.TimeoutException as e:
        return f"Error: 网络请求超时（{e}），请重新调用一次重试。"
    except Exception as e:
        return f"Error: 工具执行异常：{e}"



