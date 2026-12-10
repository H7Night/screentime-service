# screentimer-service

部署在 NAS 上的多设备屏幕时间接收、清洗与展示服务。首期接入 Android，使用 WebDAV 收取原始批次，在本地 SQLite 维护规范明细，由 ActivityWatch 展示。

首期实现清单式批次接收、原始归档、UsageEvents 清洗、ActivityWatch 发布以及每日和每周 CSV。实际 App 的导出契约在首台手机接入时核验。

- [部署及批次接收格式](docs/deployment.md)
- [NAS 端方案](docs/nas-design.md)
