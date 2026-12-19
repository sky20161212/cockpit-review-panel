## Windows x64 单文件版

下载 **cockpit-review-panel-windows-x64.exe** 即可运行。GitHub Actions 在 Windows 上完成构建和隔离自检，无需另装 Python、Rust 或下载源码压缩包。

- 已在使用 Cockpit Tools 的用户可双击打开本机面板，然后点 **只读评估**。请先安装 Cockpit CLI 并确认本机 Codex API 服务已有日志。
- 想先看效果可在 PowerShell 运行 `.\cockpit-review-panel-windows-x64.exe --demo`。演示使用 8 个虚构账号和 284 次合成请求。
- 支持 24 小时可靠性分级、5 小时同档首发、7 天趋势、授权与额度预警、标签复核和定时评估。Excel 导出需要桌面版 Microsoft Excel。

### 权限与数据

默认匿名、只读。手动写入需以 `--allow-write` 启动并在页面确认。定时同步需另行启用，生效后会持续运行，直至在设置页关闭。面板不会自动更改服务成员、调度策略或额度下限。

首次运行会将运行环境展开到当前用户的本地应用目录。程序未附加代码签名，可将下面命令的结果与本页的 **SHA256SUMS.txt** 对照。

```powershell
(Get-FileHash .\cockpit-review-panel-windows-x64.exe -Algorithm SHA256).Hash
```

原创面板采用 MIT。单 EXE 内含独立的 Cockpit Tools 原生适配器，适用 CC BY-NC-SA 4.0，限非商业使用。请参阅 [许可与署名](https://github.com/sky20161212/cockpit-review-panel/blob/main/native/NOTICE.md)、[使用说明](https://github.com/sky20161212/cockpit-review-panel#使用说明) 和 [评估算法](https://github.com/sky20161212/cockpit-review-panel/blob/main/docs/METHOD.md)。
