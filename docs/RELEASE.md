## 按标签导出邮箱 · Windows x64 单文件版

下载 **cockpit-review-panel-windows-x64.exe** 即可运行。GitHub Actions 在 Windows 上完成构建和隔离自检，无需另装 Python、Rust 或下载源码压缩包。

- 双击后点 **按标签导出邮箱**，或运行 `.\cockpit-review-panel-windows-x64.exe --tag-emails`。只需本机 Cockpit CLI 和已导入的 Codex 账号，无需评估历史、服务日志或 Excel。
- 可选择真实标签或无标签账号，先核对数量再确认下载。TXT 每行一个邮箱，自动去重并跳过 API Key 配置和无效地址。名单发生变化时拒绝旧预览。文件只含邮箱，请妥善保管。
- 若以 `--allow-write` 启动，可另行确认核验“需要重新授权”或“需要重新导入”。只移除确认恢复账号的所选标签，导出过程不触发清理。
- 想先看效果可在 PowerShell 运行 `.\cockpit-review-panel-windows-x64.exe --demo`。演示使用 8 个虚构账号和 284 次合成请求。
- 修正了同档请求全部取消时可能评为正常的问题。短窗首发不足时会说明未判定首次满载率，五小时额度下限只作提示。

### 从旧版升级

如有定时任务，建议先在旧版“设置”中停用，再在新版重新配置。新版成功保存定时计划后，旧版任务会失去执行授权，原登记可能保留。新版保存前，旧计划仍按原设置运行。

### 权限与数据

默认匿名、只读。手动写入需以 `--allow-write` 启动并在页面确认。定时同步需另行启用，生效后会持续运行，直至在设置页关闭。面板不会自动更改服务成员、调度策略或额度下限。

首次运行会将运行环境展开到当前用户的本地应用目录。程序未附加代码签名，可将下面命令的结果与本页的 **SHA256SUMS.txt** 对照。

```powershell
(Get-FileHash .\cockpit-review-panel-windows-x64.exe -Algorithm SHA256).Hash
```

原创面板采用 MIT。单 EXE 内含独立的 Cockpit Tools 原生适配器，适用 CC BY-NC-SA 4.0，限非商业使用。请参阅 [许可与署名](https://github.com/sky20161212/cockpit-review-panel/blob/main/native/NOTICE.md)、[使用说明](https://github.com/sky20161212/cockpit-review-panel#使用说明) 和 [评估算法](https://github.com/sky20161212/cockpit-review-panel/blob/main/docs/METHOD.md)。
