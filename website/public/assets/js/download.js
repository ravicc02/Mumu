/* 从 GitHub Releases 解析最新版本的安装包；读不到时保持指向发布页的备用链接。 */
(function () {
  var API = "https://api.github.com/repos/ravicc02/Mumu/releases/latest";
  var line = document.querySelector("[data-release-line]");
  var patterns = {
    windows: /^Mumu-\d+\.\d+\.\d+-windows-x64-setup\.exe$/,
    appimage: /^Mumu-\d+\.\d+\.\d+-linux-x64\.AppImage$/,
    deb: /^Mumu-\d+\.\d+\.\d+-linux-amd64\.deb$/
  };

  function fallback() {
    if (line) line.textContent = "暂时无法读取最新版本，下载按钮会打开 GitHub 发布页。";
  }

  function formatSize(bytes) {
    return bytes >= 1048576 ? (bytes / 1048576).toFixed(0) + " MB" : Math.max(1, Math.round(bytes / 1024)) + " KB";
  }

  function apply(release) {
    var assets = Array.isArray(release.assets) ? release.assets : [];
    var found = 0;
    Object.keys(patterns).forEach(function (key) {
      var asset = assets.filter(function (item) { return patterns[key].test(item.name || ""); })[0];
      var link = document.querySelector('[data-asset="' + key + '"]');
      var name = document.querySelector('[data-asset-name="' + key + '"]');
      // 只接受 GitHub 对该仓库发布资源的地址。
      if (!asset || !link || !/^https:\/\/github\.com\/ravicc02\/Mumu\/releases\/download\//.test(asset.browser_download_url || "")) return;
      link.href = asset.browser_download_url;
      link.removeAttribute("target");
      if (name) name.textContent = asset.name + " · " + formatSize(asset.size);
      found++;
    });
    var page = document.querySelector("[data-release-link]");
    if (page && /^https:\/\/github\.com\/ravicc02\/Mumu\/releases\//.test(release.html_url || "")) page.href = release.html_url;
    if (!found || !line) { fallback(); return; }
    var date = release.published_at ? new Date(release.published_at).toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric" }) : "";
    line.textContent = "最新版本 " + String(release.tag_name || "").replace(/^v/, "v") + (date ? "，发布于 " + date : "") + "。";
  }

  fetch(API, { headers: { Accept: "application/vnd.github+json" } })
    .then(function (response) { if (!response.ok) throw new Error(String(response.status)); return response.json(); })
    .then(apply)
    .catch(fallback);
})();
