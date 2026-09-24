/* 公共请求封装：统一处理 JSON、错误提示、404 等。
   页面只调这几个方法，不写裸 fetch。 */

async function apiRequest(method, url, body) {
  const options = { method: method, headers: {} };
  if (body !== undefined && body !== null) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const resp = await fetch(url, options);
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

const apiGet = (url) => apiRequest("GET", url);
const apiPost = (url, body) => apiRequest("POST", url, body);
const apiPut = (url, body) => apiRequest("PUT", url, body);
const apiPatch = (url, body) => apiRequest("PATCH", url, body);
const apiDelete = (url) => apiRequest("DELETE", url);

/* 出错时把中文原因弹给用户（开发文档要求：不是 Internal Server Error） */
function showError(err) {
  alert(err && err.message ? err.message : String(err));
}

/* 顶部导航切换。
   注意：这里不能用 document.write——它在解析结束后会把内容写到 </body> 末尾，
   导航会跑到页面最底部去，而不是留在顶栏的 #nav 里。 */
function renderNav(active) {
  const box = document.getElementById("nav");
  if (!box) return;
  const items = [
    { key: "plan", text: "今日计划", href: "/" },
    { key: "materials", text: "学习素材", href: "/materials" },
  ];
  box.innerHTML = items
    .map(
      (it) =>
        `<a class="btn btn-sm ${
          it.key === active ? "btn-primary" : "btn-outline-primary"
        }" href="${it.href}">${it.text}</a>`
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