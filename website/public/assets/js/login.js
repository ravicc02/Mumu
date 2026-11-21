/* 登录授权：只接受 Mumu 应用发起的请求，成功后把一次性授权码交给应用的本机回环地址。 */
(function () {
  var params = new URLSearchParams(location.search);
  var flow = { port: params.get("port") || "", state: params.get("state") || "", challenge: params.get("challenge") || "" };
  // 参数只读取一次，随后从地址栏移除。
  if (location.search) history.replaceState(null, "", location.pathname);

  var port = Number(flow.port);
  var valid = Number.isInteger(port) && port >= 1024 && port <= 65535
    && /^[A-Za-z0-9_-]{16,128}$/.test(flow.state) && /^[A-Za-z0-9_-]{43}$/.test(flow.challenge);

  var form = document.querySelector("[data-state=form]");
  var invalid = document.querySelector("[data-state=invalid]");
  var done = document.querySelector("[data-state=done]");
  var title = document.querySelector("[data-login-title]");
  if (!valid) {
    invalid.hidden = false;
    return;
  }
  form.hidden = false;
  form.elements.email.focus();

  var mode = "login";
  var emailInput = form.elements.email, passwordInput = form.elements.password;
  var submit = form.querySelector("[data-submit]"), label = form.querySelector("[data-submit-label]");
  var formError = form.querySelector("[data-form-error]");
  var registerOnly = form.querySelectorAll("[data-register-only]");

  function setError(name, message) {
    var node = form.querySelector('[data-error-for="' + name + '"]');
    var input = form.elements[name];
    node.hidden = !message; node.textContent = message || "";
    if (message) input.setAttribute("aria-invalid", "true"); else input.removeAttribute("aria-invalid");
  }
  function clearErrors() {
    setError("email", ""); setError("password", "");
    formError.hidden = true; formError.textContent = "";
  }
  function setMode(next) {
    mode = next;
    form.querySelectorAll("[data-mode]").forEach(function (button) { button.setAttribute("aria-pressed", String(button.dataset.mode === mode)); });
    title.textContent = mode === "login" ? "登录" : "注册";
    label.textContent = mode === "login" ? "登录并返回应用" : "注册并返回应用";
    passwordInput.autocomplete = mode === "login" ? "current-password" : "new-password";
    registerOnly.forEach(function (node) { node.hidden = mode !== "register"; });
    clearErrors();
  }
  form.querySelectorAll("[data-mode]").forEach(function (button) {
    button.addEventListener("click", function () { setMode(button.dataset.mode); });
  });

  emailInput.addEventListener("blur", function () {
    if (emailInput.value.trim() && !/^[^@\s]+@[^@\s]+\.[^@\s.]{2,}$/.test(emailInput.value.trim())) setError("email", "请输入有效的邮箱地址");
  });
  [emailInput, passwordInput].forEach(function (input) {
    input.addEventListener("input", function () { if (input.getAttribute("aria-invalid")) setError(input.name, ""); formError.hidden = true; });
  });

  var reveal = form.querySelector("[data-toggle-password]");
  reveal.addEventListener("click", function () {
    var show = passwordInput.type === "password";
    passwordInput.type = show ? "text" : "password";
    reveal.setAttribute("aria-pressed", String(show));
    reveal.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
  });

  function busy(on) {
    submit.disabled = on; form.setAttribute("aria-busy", String(on));
    label.textContent = on ? "正在验证…" : (mode === "login" ? "登录并返回应用" : "注册并返回应用");
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    clearErrors();
    var email = emailInput.value.trim(), password = passwordInput.value;
    var bad = false;
    if (!/^[^@\s]+@[^@\s]+\.[^@\s.]{2,}$/.test(email)) { setError("email", "请输入有效的邮箱地址"); bad = true; }
    if (mode === "register" ? password.length < 8 : !password) { setError("password", mode === "register" ? "密码至少需要 8 位" : "请输入密码"); bad = true; }
    if (bad) { form.querySelector("[aria-invalid]").focus(); return; }

    busy(true);
    fetch("/api/auth/" + mode, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email: email, password: password, port: port, state: flow.state, challenge: flow.challenge })
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) { return { ok: response.ok, status: response.status, data: data }; });
    }).then(function (result) {
      if (!result.ok) {
        var message = result.data.error || "登录失败，请稍后重试。";
        if (result.data.code === "email") setError("email", message);
        else if (result.data.code === "password") setError("password", message);
        else { formError.textContent = message; formError.hidden = false; }
        busy(false);
        var first = form.querySelector("[aria-invalid]");
        if (first) first.focus();
        return;
      }
      var target = String(result.data.redirect || "");
      // 只允许回到本机回环地址上应用监听的端口。
      if (target.indexOf("http://127.0.0.1:" + port + "/callback?") !== 0) {
        formError.textContent = "授权响应无效，请回到应用重新登录。"; formError.hidden = false; busy(false); return;
      }
      form.hidden = true; done.hidden = false;
      title.textContent = "已登录";
      done.querySelector("[data-done-text]").textContent = (result.data.email || "你的账号") + "，正在返回 Mumu。";
      done.focus();
      // 浏览器一般立即跳走；仍停在此页说明没能唤起应用，再给出下一步。
      setTimeout(function () { done.querySelector("[data-done-hint]").hidden = false; }, 5000);
      location.replace(target);
    }).catch(function () {
      formError.textContent = "无法连接服务器，请检查网络后重试。"; formError.hidden = false; busy(false);
    });
  });
})();
