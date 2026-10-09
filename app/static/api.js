/* 公共请求封装：统一处理 JSON、错误提示、超时、中文兜底。
   页面只调这几个方法，不写裸 fetch。
   v1.20 起：每个请求都带超时；超时和"连不上服务器"一律翻成中文再抛，
   用户 alert 到的不会是英文 Failed to fetch。 */

const API_TIMEOUT_MS = 30000; // 普通请求（读写文件级别的活儿）30 秒
const API_SLOW_TIMEOUT_MS = 180000; // 走大模型的请求 180 秒（后端单步 LLM 超时 60s，留足余量）
/* 哪些 URL 算"慢请求"：拆解（steps）、对话（chat）、模型测试 / 模型列表。
   关键词匹配就够——这几种路径在本项目里只被 LLM 链路用到。 */
const API_SLOW_URL = ["/steps", "/chat", "/api/llm/test", "/api/llm/models"];

async function apiRequest(method, url, body, opts) {
  const slow = API_SLOW_URL.some((p) => url.includes(p));
  const timeoutMs = (opts && opts.timeoutMs) || (slow ? API_SLOW_TIMEOUT_MS : API_TIMEOUT_MS);
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  const options = { method: method, headers: {}, signal: ctrl.signal };
  if (body !== undefined && body !== null) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let resp = null;
  try {
    resp = await fetch(url, options);
  } catch (e) {
    // fetch 自己抛错只有两种：超时（我们 abort 的）和网络层问题，都翻成中文
    if (e && (e.name === "AbortError" || e.name === "TimeoutError")) {
      throw new Error(
        `请求超时（${Math.round(timeoutMs / 1000)} 秒没有响应）：服务器可能在等大模型返回，稍等再试；若一直这样，看一眼 python run.py 是否卡住`
      );
    }
    throw new Error(
      `连不上服务器：请确认 python run.py 是否在跑、网络是否正常（原始错误：${(e && e.message) || e}）`
    );
  } finally {
    clearTimeout(timer); // 超时只管"等响应"这一段；拿到响应后的读体不再计时
  }
  let data = null;
  try {
    data = await resp.json();
  } catch (e) {
    data = null;
  }
  if (!resp.ok) {
    // FastAPI 的错误格式是 {"detail": "..."}；校验错误时 detail 是数组
    let msg = "请求失败：" + resp.status;
    if (data && data.detail) {
      msg = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    }
    throw new Error(msg);
  }
  return data;
}

const apiGet = (url, opts) => apiRequest("GET", url, null, opts);
const apiPost = (url, body, opts) => apiRequest("POST", url, body, opts);
const apiPut = (url, body, opts) => apiRequest("PUT", url, body, opts);
const apiPatch = (url, body, opts) => apiRequest("PATCH", url, body, opts);
const apiDelete = (url, opts) => apiRequest("DELETE", url, null, opts);

/* 出错时把中文原因弹给用户（开发文档要求：不是 Internal Server Error） */
function showError(err) {
  alert(err && err.message ? err.message : String(err));
}

/* 顶部导航切换：三个页面共用一个"分段控件"——一个圆角容器里并排三个入口，
   当前页高亮。比原来三个各自带边框的按钮更轻、更省地方，顶栏也就不挤了。
   注意：这里不能用 document.write——它在解析结束后会把内容写到 </body> 末尾，
   导航会跑到页面最底部去，而不是留在顶栏的 #nav 里。 */
function renderNav(active) {
  const box = document.getElementById("nav");
  if (!box) return;
  const items = [
    { key: "plan", text: "今日计划", href: "/" },
    { key: "materials", text: "学习素材", href: "/materials" },
    { key: "providers", text: "模型配置", href: "/providers" },
    { key: "usage", text: "Token 用量", href: "/usage" },
  ];
  box.innerHTML = items
    .map(
      (it) =>
        `<a class="nav-link${it.key === active ? " is-active" : ""}" href="${it.href}">${it.text}</a>`
    )
    .join("");
}

/* html 转义，防止笔记内容里的标签破坏页面 */
function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}