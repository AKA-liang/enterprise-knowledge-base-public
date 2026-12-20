import { completeLogout } from "./api/auth";

const title = document.querySelector<HTMLElement>("#logout-title");
const status = document.querySelector<HTMLElement>("#logout-status");
const retry = document.querySelector<HTMLButtonElement>("#logout-retry");

async function redirectToFreshLogin() {
  if (retry) retry.hidden = true;
  if (title) title.textContent = "正在安全退出";
  if (status) status.textContent = "正在清理当前会话并返回登录页。";
  try {
    await completeLogout();
  } catch {
    if (title) title.textContent = "身份服务暂时不可用";
    if (status) status.textContent = "无法打开新的登录页，请稍后重试。";
    if (retry) retry.hidden = false;
  }
}

retry?.addEventListener("click", () => void redirectToFreshLogin());
void redirectToFreshLogin();
