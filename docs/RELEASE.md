## v0.3.0 · 按标签导出邮箱、密码和 2FA

下载 **cockpit-review-panel-windows-x64.exe** 即可运行。GitHub Actions 在 Windows 上完成构建和隔离自检，无需另装 Python、Rust 或下载源码压缩包。

- 双击后点 **按标签导出邮箱**，或运行 `.\cockpit-review-panel-windows-x64.exe --tag-emails`。只需本机 Cockpit CLI 和已导入的 Codex 账号，无需评估历史、服务日志或 Excel。
- 新增 **邮箱----密码----2FA密钥** 格式，明确勾选确认后下载 `cockpit-accounts.txt`。只读取对应账号在 Cockpit 中已保存的字段，缺失字段留空；不从令牌推导密码，不关联独立 2FA 保管箱。
- 默认仍为 **仅邮箱**。两种格式均按真实标签或无标签账号选择，UTF-8、每行一个账号。跳过 API Key 配置和无效地址；三列资料仅合并资料完全相同的重复邮箱。冲突、换行、控制字符、`----` 或邮箱、密码以 `-` 结尾等会产生分隔歧义的情况会停止整批导出。
- 凭据仅在确认后的下载路径读取，不进入页面预览、评估历史或任务日志。切换格式需重新确认，名册变化或重复使用预览会被拒绝。三列 TXT 是明文文件，请妥善保管。
- 若以 `--allow-write` 启动，可另行确认核验“需要重新授权”或“需要重新导入”。只移除确认恢复账号的所选标签，导出过程不触发清理。
- 想先看效果可在 PowerShell 运行 `.\cockpit-review-panel-windows-x64.exe --demo`。演示使用 8 个虚构账号和 284 次合成请求。
- 保留 v0.2.0 的单标签恢复清理、定时任务升级授权和全取消请求评级修正。

### 从旧版升级

如有定时任务，建议先在旧版“设置”中停用，再在新版重新配置。新版成功保存定时计划后，旧版任务会失去执行授权，原登记可能保留。新版保存前，旧计划仍按原设置运行。

### 权限与数据

默认匿名、只读。手动写入需以 `--allow-write` 启动并在页面确认。定时同步需另行启用，生效后会持续运行，直至在设置页关闭。面板不会自动更改服务成员、调度策略或额度下限。

首次运行会将运行环境展开到当前用户的本地应用目录。程序未附加代码签名，可将下面命令的结果与本页的 **SHA256SUMS.txt** 对照。

```powershell
(Get-FileHash .\cockpit-review-panel-windows-x64.exe -Algorithm SHA256).Hash
```

原创面板采用 MIT。单 EXE 内含独立的 Cockpit Tools 原生适配器，适用 CC BY-NC-SA 4.0，限非商业使用。请参阅 [许可与署名](https://github.com/sky20161212/cockpit-review-panel/blob/main/native/NOTICE.md)、[使用说明](https://github.com/sky20161212/cockpit-review-panel#使用说明) 和 [评估算法](https://github.com/sky20161212/cockpit-review-panel/blob/main/docs/METHOD.md)。
