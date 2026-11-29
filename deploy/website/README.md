# 官网部署示例

官网和登录服务是同一个 FastAPI 进程，nginx 反向代理到 127.0.0.1:8890。域名、证书路径和公开来源都是部署配置，不写进仓库。

1. 把仓库的 `website/` 放到 `/opt/mumu-site/website`，建立虚拟环境并安装 `fastapi` 与 `uvicorn`。
2. 创建用户 `mumu-site` 和目录 `/var/lib/mumu-site`（账号库所在位置，需要备份）。
3. 在单元文件里补上 `Environment=MUMU_SITE_ORIGIN=https://你的域名`（用于 canonical、sitemap 与分享图地址），安装 [mumu-site.service](mumu-site.service)，`systemctl enable --now mumu-site`。
4. 参照 [nginx-site.conf.example](nginx-site.conf.example) 配置 nginx：把 `example.com` 换成自己的域名并申请证书。

`MUMU_SITE_TRUST_PROXY=1` 让服务按 nginx 设置的 `X-Real-IP` 做登录限流，只能在服务只监听回环地址、前面有 nginx 时启用。开发时可用 `MUMU_AUTH_ORIGIN=http://127.0.0.1:8890` 连接本机服务。官方版在维护者环境的 `desktop/product.local.json` 设置公开 `website` 地址，使用 `desktop/product.local.json.example` 作为结构参考。
