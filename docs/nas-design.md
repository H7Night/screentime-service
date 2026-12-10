# ScreenTime NAS 端方案

## 首期目标

先跑通一台 Android 的导出包到 NAS，再验证真实 WebDAV 上传。现有 App 已安装，NAS 侧以它实际生成的包、字段和上传行为为准。用一份本地样本确认清单、时间单位、设备标识、结束信号和快照覆盖范围。账号、密码和真实样本留在本地。

```text
Android App → HTTPS WebDAV → 上传暂存区 → 校验 → raw
                                                  ↓
                                         Python → clean/SQLite
                                                    ├→ ActivityWatch
                                                    └→ reports
```

## 存储与接收

| 目录 | 职责 |
| --- | --- |
| `screenTime/raw/<platform>/<device_id>/<YYYY>/<MM>/<DD>/<batch_id>/` | 经校验的原始批次，按采集日归档。保留完整快照、增量、清单及原始文件名 |
| `screenTime/clean/` | 本地 SQLite 和可重建的标准导出 |
| `screenTime/reports/` | 每日、每周 Markdown 或 CSV |
| `screenTime/config/` | 设备别名、应用名称、分类规则与报表时区 |
| `screenTime/state/` | 上传暂存、接收记录、失败原因与发布状态 |
| `screenTime/activitywatch/` | ActivityWatch 数据卷和配置 |

设备使用永久 `device_id`，名称可修改并用于显示。App 已有稳定 ID 就沿用。若样本仅提供设备名，由 NAS 为该上传来源登记稳定 ID，改名时更新别名。平台值预留 `android`、`harmonyos`、`ios`、`macos`、`windows`。

客户端看到的 WebDAV 路径可以是 `screenTime/raw`，服务端将它映射到暂存区。上传账号只可写所属设备的暂存目录。需要 WebDAV 下载时，将 `screenTime/clean/exports` 以只读方式发布，SQLite 由 NAS 的处理进程直接打开。

接收程序等到 App 的完成信号出现后才处理。若 App 支持最后上传 manifest，使用清单记录的路径、大小、SHA-256 验证暂存副本。若 App 发送单个导出包，则先验证包完整性并计算哈希。多文件上传缺少可靠结束信号时，先用手动导入闭环验证，再确定自动接收契约。正式归档采用同文件系统内的原子发布，并显式禁止覆盖。相同设备和批次 ID 的同内容重传复用接收记录，不同内容留在暂存区并标记冲突。无现成批次 ID 时可用包的 SHA-256 标识相同字节的重传。App 若支持查询校验回执，通过只读路径提供。

## 清洗和报表

一个 Python 处理服务承担校验、清洗、发布和报表。保存批次哈希、解析版本、映射规则版本和原始来源。SQLite 将单批处理结果和处理状态放在同一事务内。原始归档保留，可用固定版本和映射规则重建明细。

- Android 原始快照与增量一起保存。优先从有明确开始和结束证据的 UsageEvents 推导会话，按设备和数据来源处理重叠窗口。系统聚合时长独立入库，保留其统计区间。缺失边界标记为不完整。能读取 Root 快照的范围由样本验证。
- 会话字段使用 `device_id`、`platform`、`app_id`、`app_name`、`category`、`title`、`start_utc`、`end_utc`、`source`、`source_timezone` 和原始批次引用。未知字段保留为空。时长由 UTC 的起止计算，设备时区保留为 IANA 名称（来源有提供时）。
- 报表按配置的 IANA 时区划分自然日，默认跟随部署时区。跨午夜的会话按当地午夜切分，并在 UTC 时间线上计算每段长度，覆盖夏令时产生的 23 或 25 小时自然日。只有聚合时长的来源独立汇报其覆盖范围。
- 日报与周报分别列出各设备累计时长和跨设备可定界会话的区间并集时长，并标明各指标覆盖范围。App 排名沿用设备累计口径。

## ActivityWatch 与部署

ActivityWatch 作为可重建的展示层，NAS 以 Docker Compose 常驻运行 `aw-server-rust` 和 Python 处理服务。使用固定的上游版本或提交及其 `scripts/Dockerfile` 构建 Web UI 和服务端，持久化 ActivityWatch 数据卷。处理服务使用 Compose 内网访问 ActivityWatch。浏览器通过受限的 HTTPS 入口访问。现有 Caddy 和 Dufs 用于上传，正式上线前验证上传身份的目录权限和 Android 对证书的信任。依赖的秘密为 WebDAV 上传凭据和 HTTPS 入口的访问凭据，均由部署环境提供。

Android 每台设备使用 `aw-watcher-android_<device_id>`，桶类型为 `currentwindow`。输出事件使用 UTC `timestamp`、以秒计的 `duration` 和 `data.app`、`data.title`。以清洗后的稳定记录标识跟踪待发布内容。恰好在 AW 接收后、SQLite 记录成功前中断时，重试前读取目标时间窗并核对，避免重复插入。清洗规则变更时先生成新的导出和验证桶，再切换展示。SQLite 与 AW 可分别从持久卷和原始归档恢复。

桌面后续优先保留原生 ActivityWatch 桶及 AFK 数据，先验证原生导出作为 NAS 原始输入和增量导入。桶 ID 从实际导出读取。iOS 的 macOS 屏幕时间同步在能验证数据覆盖与设备归属后再接入。鸿蒙留待实机验证导出格式。

- [aw-server-rust 上游 Docker 构建](https://github.com/activitywatch/aw-server-rust#docker)
- [ActivityWatch REST API](https://docs.activitywatch.net/en/latest/api/rest.html)
- [ActivityWatch 桶与事件](https://docs.activitywatch.net/en/latest/buckets-and-events.html)

## 推进和验收

1. 用合成样本及已安装 App 的本地真实导出确认 Android 接口。检查错哈希、关闭网络、中断后续传、同内容重试、同 ID 冲突和进程重启恢复。正式归档内容必须可逐文件重验。
2. 完成 Android 清洗。验证重叠导出、缺失结束事件、23:45–00:15 切成两段 15 分钟、夏令时边界和两个设备重叠时的区间并集。
3. 验证 `docker compose config`、持久卷和 AW 导入，确认重导入后数量和总时长一致，并在 Web UI 核对单设备结果。先验收合成数据，再配置真实 WebDAV 凭据做首台 Android 的端到端验收。
4. 用已归档批次重建 SQLite 和 AW 验证数据，核对日报与周报，再接入下一台设备。
