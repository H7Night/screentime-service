# 部署与首批验收

## 准备

将项目部署到 NAS 上的服务目录。数据目录应与 Git 工作区分开。处理进程与 WebDAV 使用同一 NAS UID/GID，运行目录须由此用户写入。Compose 默认将 ActivityWatch 和可选 WebDAV 绑定到环回地址。浏览器可以通过 SSH 转发或带访问控制的 HTTPS 反代访问 ActivityWatch。Caddy 若运行在容器内，需要加入约定的 Docker 网络后经服务名反代。

```sh
export SCREENTIME_DATA=/path/to/screenTime
export PROCESSOR_UID=$(id -u) PROCESSOR_GID=$(id -g)
mkdir -p "$SCREENTIME_DATA/state/incoming" "$SCREENTIME_DATA/state/receipts"
docker compose config -q
docker compose build
docker compose up -d processor activitywatch
docker compose logs processor
```

可先使用本地或离线导入。启用专用 WebDAV 时，根据 `dufs.example.yaml` 创建仅在部署机器可读的 `dufs.local.yaml`，填写设备 ID 和上传凭据。先在挂载目录内建好 `state/incoming/android/<device_id>` 与 `state/receipts/android/<device_id>`，然后执行 `docker compose --profile webdav up -d webdav`。通过 HTTPS 反代提供 `/screenTime/raw/` 与 `/screenTime/receipts/`。先验证该账号能上传到所属设备目录，再验证无法写回执、无法读写其他设备目录。SQLite 保留在 NAS 本地。

## 当前接收格式

先以合成批次验证，再用 Tracker 导出的 ZIP 验证离线导入。将批次文件复制到 `state/incoming/android/<device_id>/<YYYY>/<MM>/<DD>/<batch_id>/`，设备 ID 和批次 ID 从清单读取，日期使用采集日期。WebDAV 使用相同的相对路径，根目录为 `/screenTime/raw/`。

无论离线复制还是 WebDAV 上传，都先传数据文件，最后放置 `manifest.json`，避免处理器读取未完成的批次。清单包含整数 `schema_version: 1`、`platform: android`、与路径一致的 `device_id` 和 `batch_id`，以及 `files` 数组。每条文件记录包含直接文件名 `path`、字节数和 SHA-256 `sha256`。字节数可用 Tracker 的 `bytes` 或旧格式的 `size_bytes`，值必须是非负整数，两者同时出现时必须相等。归档保留原始清单字节。目录禁止符号链接。原始快照作为清单中的普通文件归档。当前清洗读取 `usage-events.jsonl`，每行包含字符串 `package_name`、整数 `timestamp_ms` 和整数 `event_type`，其中 1 和 2 分别表示进入和离开前台。只有证据充分的完整区间会发布。

成功校验后可在 `state/receipts` 或 WebDAV 只读路径看到对应批次 JSON 回执。回执确认原始文件已归档。SQLite、日报/周报 CSV 以及 ActivityWatch 会随后处理。如果 ActivityWatch 数据卷重建，可在停止处理进程后使用相同环境和数据卷运行 `docker compose run --rm processor --republish`，再启动常驻处理进程。

```sh
python3 -m unittest discover -s tests -v
```

## 使用上游发布二进制构建 ActivityWatch 镜像

源码拉取或镜像源不可用时，可在联网机器从 [ActivityWatch v0.14.3 Linux x86_64 发布包](https://github.com/ActivityWatch/activitywatch/releases/tag/v0.14.3) 提取 `activitywatch/aw-server-rust/aw-server-rust`，存为部署目录中的 `aw-release/aw-server-rust`。备用 Dockerfile 校验此二进制的 SHA-256。将 `AW_IMAGE=screentime-aw:v0.14.3-amd64` 写入部署环境。

```sh
docker build -f Dockerfile.aw-release -t screentime-aw:v0.14.3-amd64 .
docker compose up -d --no-build activitywatch
```

ActivityWatch 默认绑定 NAS 的 `127.0.0.1:5600`。可通过 `ssh -L 5600:127.0.0.1:5600 user@nas` 转发，再打开 `http://localhost:5600/`。

## 直接提供 LAN HTTPS

如果使用独立入口，准备含 NAS IP SAN 的服务证书及密钥，放入部署目录的 `tls/`，命名为 `leaf.crt` 和 `leaf.key`。也可用 `WEBDAV_TLS_DIR` 指定其他目录。部署变量 `WEBDAV_BIND_IP` 指向 NAS 的 LAN 地址，端口默认 5443。将 CA 公共证书交给客户端，CA 私钥和服务器私钥留在部署环境。

```sh
docker compose -f compose.yaml -f compose.webdav-tls.yaml --profile webdav up -d processor activitywatch webdav
python3 webdav_upload.py export.zip --url https://nas-address:5443/screenTime \
  --user device-account --ca /path/to/ca.crt
```

为每台设备开立独立账号，并用导出清单中的 `device_id` 配置其路径。上传工具接受 Tracker 的 `bytes` 文件长度字段及兼容字段 `size_bytes`。程序会验证 ZIP 内容，上传清单后等待与原始清单哈希匹配的回执。服务器禁止覆盖时，重传会核对已有文件的 SHA-256。App 设置页也可选用同一 CA 公共证书并手动上传最近一个完整批次。
