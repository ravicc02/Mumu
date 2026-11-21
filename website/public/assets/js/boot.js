/* 首屏前同步写入主题，避免亮暗闪烁。必须是同步脚本。 */
(function () {
  var theme = null;
  try { theme = localStorage.getItem("mumu:site-theme"); } catch (error) { theme = null; }
  var dark = theme === "dark" || (theme !== "light" && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.classList.add("js");
  if (dark) document.documentElement.classList.add("dark");
})();
