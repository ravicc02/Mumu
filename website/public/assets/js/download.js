/* 从 GitHub Releases 解析最新版本的安装包；读不到时保持指向发布页的备用链接。 */
(function () {
  var API = "https://api.github.com/repos/ravicc02/Mumu/releases/latest";
  var line = document.querySelector("[data-release-line]");
  var grid = document.querySelector("[data-dl-grid]");
  var announce = document.querySelector("[data-announce]");
  var patterns = {
    windows: /^Mumu-\d+\.\d+\.\d+-windows-x64-setup\.exe$/,
    appimage: /^Mumu-\d+\.\d+\.\d+-linux-x64\.AppImage$/,
    deb: /^Mumu-\d+\.\d+\.\d+-linux-amd64\.deb$/
  };
  var checksums = { windows: /^SHA256SUMS\.txt$/, linux: /^SHA256SUMS-linux-x64\.txt$/ };
  var assetHost = /^https:\/\/github\.com\/ravicc02\/Mumu\/releases\/download\//;

  // 识别到的系统放在最前并作为主按钮，另一个系统退为次要。
  var recommended = document.documentElement.dataset.os || "windows";
  grid.dataset.recommended = recommended;
  document.querySelectorAll(".dl-card").forEach(function (card) {
    var primary = card.dataset.os === recommended;
    card.querySelectorAll("[data-asset]").forEach(function (button, index) {
      var isMain = primary && index === 0;
      button.classList.toggle("button--primary", isMain);
      button.classList.toggle("button--secondary", !isMain);
    });
  });

  // 少于 300 毫秒的等待不显示任何提示。
  var waiting = setTimeout(function () { if (line && !line.textContent) line.textContent = "正在读取版本…"; }, 300);

  function formatSize(bytes) {
    return bytes >= 1048576 ? Math.round(bytes / 1048576) + " MB" : Math.max(1, Math.round(bytes / 1024)) + " KB";
  }

  function fallback() {
    clearTimeout(waiting);
    if (line) line.textContent = "无法读取最新版本，下载按钮将打开发布页。";
  }

  function apply(release) {
    clearTimeout(waiting);
    var assets = Array.isArray(release.assets) ? release.assets : [];
    var found = 0;
    // 只接受 GitHub 对该仓库发布资源的地址。
    function find(pattern) {
      return assets.filter(function (item) { return pattern.test(item.name || "") && assetHost.test(item.browser_download_url || ""); })[0];
    }
    Object.keys(patterns).forEach(function (key) {
      var asset = find(patterns[key]);
      var link = document.querySelector('[data-asset="' + key + '"]');
      if (!asset || !link) return;
      link.href = asset.browser_download_url;
      link.removeAttribute("target");
      link.setAttribute("download", "");
      link.title = asset.name;
      link.querySelector(".size").textContent = formatSize(asset.size);
      found++;
    });
    Object.keys(checksums).forEach(function (key) {
      var asset = find(checksums[key]);
      var link = document.querySelector('[data-checksum="' + key + '"]');
      if (asset && link) { link.href = asset.browser_download_url; link.removeAttribute("target"); }
    });
    if (!found || !line) { fallback(); return; }
    var date = release.published_at ? new Date(release.published_at).toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric" }) : "";
    line.textContent = String(release.tag_name || "") + (date ? " · " + date : "");
  }

  // 点击下载后给出明确反馈，几秒后恢复。
  document.querySelectorAll("[data-asset]").forEach(function (link) {
    link.addEventListener("click", function () {
      if (!link.hasAttribute("download")) return;
      var label = link.querySelector(".label"), original = label.textContent;
      label.textContent = "已开始下载";
      link.setAttribute("aria-disabled", "true");
      if (announce) announce.textContent = "已开始下载 " + (link.title || original);
      setTimeout(function () { label.textContent = original; link.removeAttribute("aria-disabled"); }, 4000);
    });
  });

  fetch(API, { headers: { Accept: "application/vnd.github+json" } })
    .then(function (response) { if (!response.ok) throw new Error(String(response.status)); return response.json(); })
    .then(apply)
    .catch(fallback);
})();
