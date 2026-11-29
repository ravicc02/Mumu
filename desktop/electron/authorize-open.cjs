// 打开授权网页：把「入口创建成功」和「浏览器打开成功」分开报告。
// 交接或打开失败时保留已创建的入口，调用方可以直接重试打开，不需要轮换入口。
function messageOf(cause) {
  const text = String((cause && cause.message) || "").trim();
  return text || "未知原因";
}

function validateAuthorizeUrl(url, origin, identifier) {
  let target;
  try { target = new URL(url); }
  catch { throw new Error("授权入口地址无效"); }
  const expected = new URL(origin).origin;
  if (target.origin !== expected || target.pathname !== "/authorize/" + identifier) {
    throw new Error("授权入口地址无效");
  }
  return target;
}

function retryableError(message, entrance) {
  const error = new Error(message);
  error.entrance = entrance;
  error.retryable = true;
  return error;
}

async function openAuthorizePage({ hostedRequest, origin, openExternal }) {
  const current = await hostedRequest("/api/hosted/entrance");
  let entrance = current;
  if (!entrance || entrance.revoked) entrance = await hostedRequest("/api/hosted/entrance", "POST");
  if (!entrance || !entrance.identifier) throw new Error("授权入口创建失败");

  let handoff;
  try {
    handoff = await hostedRequest("/api/hosted/handoff", "POST", { entrance: entrance.identifier });
  } catch (cause) {
    throw retryableError("授权入口已创建，但交接失败：" + messageOf(cause), entrance.identifier);
  }

  const target = validateAuthorizeUrl(handoff && handoff.url, origin, entrance.identifier);
  try {
    await openExternal(target.href);
  } catch (cause) {
    throw retryableError("授权入口已创建，但系统浏览器未能打开：" + messageOf(cause), entrance.identifier);
  }
  return { identifier: entrance.identifier, opened: true };
}

module.exports = { openAuthorizePage, validateAuthorizeUrl };
