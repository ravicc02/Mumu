/* 主题切换、平台轮播与当前页高亮。 */
(function () {
  var root = document.documentElement;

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
    // 复制一份内容，使 translateX(-50%) 首尾相接；副本对辅助技术隐藏且不可聚焦。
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

  var path = location.pathname.replace(/\/$/, "") || "/";
  document.querySelectorAll(".site-nav a").forEach(function (link) {
    var target = new URL(link.href, location.href);
    if (!target.hash && target.pathname.replace(/\/$/, "") === path) link.setAttribute("aria-current", "page");
  });
})();
