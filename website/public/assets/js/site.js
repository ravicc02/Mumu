/* 主题切换、系统识别、平台轮播与导航高亮。 */
(function () {
  var root = document.documentElement;

  // 系统识别：下载按钮直接写明为哪个系统，下载页据此把对应卡片放在最前。
  var agent = navigator.userAgent || "";
  var os = /Windows/.test(agent) ? "windows" : /Android|CrOS/.test(agent) ? "" : /Linux|X11/.test(agent) ? "linux" : "";
  if (os) root.dataset.os = os;
  var ctaText = { windows: "下载 Windows 版", linux: "下载 Linux 版" }[os];
  if (ctaText) document.querySelectorAll("[data-cta-label]").forEach(function (label) { label.textContent = ctaText; });

  var themeButton = document.querySelector("[data-theme-toggle]");
  if (themeButton) {
    themeButton.addEventListener("click", function () {
      var dark = !root.classList.contains("dark");
      // 切换瞬间关闭过渡，避免带 transition 的 background 锁住旧主题的值。
      root.classList.add("ds-theme-switching");
      root.classList.toggle("dark", dark);
      try { localStorage.setItem("mumu:site-theme", dark ? "dark" : "light"); } catch (error) { /* 无存储时只对当前页生效 */ }
      requestAnimationFrame(function () { requestAnimationFrame(function () { root.classList.remove("ds-theme-switching"); }); });
    });
  }

  var marquee = document.querySelector("[data-marquee]");
  if (marquee) {
    var track = marquee.querySelector(".marquee-track");
    // 复制一份内容，使 translateX(-50%) 首尾相接；副本对辅助技术隐藏。
    Array.prototype.slice.call(track.children).forEach(function (item) {
      var copy = item.cloneNode(true);
      copy.setAttribute("aria-hidden", "true");
      track.appendChild(copy);
    });
    var toggle = document.querySelector("[data-marquee-toggle]");
    if (toggle) {
      toggle.addEventListener("click", function () {
        var paused = toggle.getAttribute("aria-pressed") !== "true";
        toggle.setAttribute("aria-pressed", String(paused));
        toggle.setAttribute("aria-label", paused ? "继续平台轮播" : "暂停平台轮播");
        if (paused) marquee.setAttribute("data-paused", ""); else marquee.removeAttribute("data-paused");
      });
    }
  }

  // 导航：当前页高亮；首页按滚动位置高亮平台或功能。
  var path = location.pathname.replace(/\/$/, "") || "/";
  var links = Array.prototype.slice.call(document.querySelectorAll(".site-nav a"));
  links.forEach(function (link) {
    var target = new URL(link.href, location.href);
    if (!target.hash && target.pathname.replace(/\/$/, "") === path) link.setAttribute("aria-current", "page");
  });
  if (path === "/" && "IntersectionObserver" in window) {
    var spy = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        links.forEach(function (link) {
          var hash = new URL(link.href, location.href).hash;
          if (hash === "#" + entry.target.id) link.setAttribute("aria-current", "location"); else if (link.getAttribute("aria-current") === "location") link.removeAttribute("aria-current");
        });
      });
    }, { rootMargin: "-40% 0px -55% 0px" });
    ["platforms", "features"].forEach(function (id) { var section = document.getElementById(id); if (section) spy.observe(section); });
  }
})();
