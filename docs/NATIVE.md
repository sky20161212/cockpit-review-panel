# 原生标签适配器

`cockpit-tag-review.exe` 供 Windows 用户在本机读取 Cockpit 账号标签、预检计划，以及在明确启用写入后更新标签。它使用 Cockpit Tools v1.6.1 的本地存储模块读取加密记录。Windows 单 EXE 包含这个独立程序。使用源码运行完整评估时，需要先按下方步骤编译。仅生成合成演示无需适配器。

## 构建和自测

在仓库根目录打开 PowerShell。准备 Rust stable 的 MSVC 工具链、Visual Studio C++ Build Tools 和 Windows SDK。首次在线构建还需 Cargo 可以访问 crates.io、系统 `curl.exe` 可以访问 raw.githubusercontent.com。Rust crate 版本由 `native/Cargo.lock` 锁定。

```powershell
cargo build --release --locked --manifest-path native/Cargo.toml
.\native\target\release\cockpit-tag-review.exe selftest
```

默认生成 `native/target/release/cockpit-tag-review.exe`。如已配置 `CARGO_TARGET_DIR`，可执行文件位于该目录下的 `release`。自测在系统临时目录内创建随机命名的独立账号库，生成测试密钥和虚构记录，完成后清理。它覆盖标签变更、回读、陈旧计划、备份核查和授权标签清理。

如本机已有上游源码，可在构建前将 `COCKPIT_REVIEW_UPSTREAM` 设为对应检出目录。构建器按上游仓库相对路径读取四个文件，并验证原始字节。如 Git 将 LF 转换为 CRLF，校验会失败。离线构建还需先备好锁文件中的 crates；满足条件后可给上述 Cargo 命令加上 `--offline`。

## 命令及权限

| 命令 | 输入及行为 |
| --- | --- |
| `--license` | 显示内置的原生适配器许可、上游署名、变动说明和来源链接。 |
| `selftest` | 使用合成记录测试，返回码 0 表示通过。 |
| `capabilities` | 返回适配器版本、协议版本和支持功能，不初始化或读取账号库。 |
| `read-pool` | 读取本机服务配置，返回配置摘要、池成员和暂停状态。 |
| `read-meta <ids.json>` | 从 JSON 账号 ID 数组读取请求，返回标签及经过筛选的评估字段。输出含本地账号 ID 和用户标签，适合留在本机使用。 |
| `export-credentials --confirm-sensitive-export` | 从标准输入接收所选账号的 `[{id,email,tags}]`，核对当前身份、标签和账号类型后，通过标准输出返回 `rows` 中的 `id`、`email`、`account_password`、`two_factor_secret`。最多 10000 个账号、4 MiB 请求；缺失字段为 null；不输出令牌。仅供明确确认的本机资料导出调用。 |
| `verify <plan.json> <sha256> <max>` | 核验普通标签计划、当前标签和服务快照。 |
| `verify-reauth <plan.json> <sha256> <max>` | 核验授权标签清理计划及恢复证据。 |
| `apply <plan.json> <sha256> <max>` | 最多按计划修改指定数量的账号，每次改动后回读。 |
| `clear-reauth <plan.json> <sha256> <max>` | 根据计划移除指定的授权提示标签，保留其他标签和账号字段。 |

真实账号库位于当前 Windows 用户的 `%USERPROFILE%\.cockpit_tools`。默认允许读取及核验。仅当本进程的 `COCKPIT_REVIEW_ALLOW_WRITE` 精确为 `1` 时，适配器接受 `apply` 和 `clear-reauth`。计划摘要是原始 UTF-8 JSON 文件的 SHA-256。`max` 为本次最多变更的行数，范围为 0 到计划行数。批量写入逐行完成，发生冲突后已经成功写入的行会保留，可重新评估并核对剩余行。

资料导出复用相同的上游只读存储 API，独立于标签写入权限。仅读取账号本身的已保存字段，兼容上游 `accountPassword` / `password` 和 `twoFactorSecret` / `accountTwoFactorSecret` 别名；字段类型异常或别名冲突会拒绝导出。普通 `read-meta` 不包含这些字段。请求和响应经管道传递，不创建凭据临时文件，错误消息不回显账号或字段值。

`export-credentials` 失败时通过 stderr 返回固定 JSON 错误码：`selection_stale`、`credential_invalid`、`unsupported_account` 或 `adapter_unavailable`，不回显底层资料。其他命令保留原有错误协议。

完整导出测试可用 `--features test-fixtures --bin cockpit-test-fixture` 构建独立夹具生成器，执行 `prepare <新的绝对路径>` 创建固定虚构账号的独立 profile。该路径必须不存在，重复调用会拒绝覆盖。普通构建不生成该程序，Windows EXE 的载荷也不包含它。完整测试用实际适配器读取此库，并比较读取前后的全部文件。

## 外部代码与分发

[`THIRD_PARTY_LICENSES.txt`](../native/THIRD_PARTY_LICENSES.txt) 列出 `native/Cargo.lock` 锁定的第三方 Rust 依赖。构建脚本按 Cargo 解析出的实际源码路径收集许可与声明原文。未随包提供独立许可文件的依赖会保留包名、版本和 SPDX 许可表达式。Windows 单 EXE 随附这份清单，可离线查阅。

原创面板采用 MIT。`native/` 及链接上游模块的适配器采用 **CC BY-NC-SA 4.0**，保留作者 jlcodes（GitHub 用户 jlcodes99）及 Cockpit Tools 贡献者的署名。改编作品的分享须遵守非商业性使用与相同方式共享条款。上游 README 说明商业使用需要单独书面授权。其他 Rust crate 受各自许可证约束。[许可全文](https://creativecommons.org/licenses/by-nc-sa/4.0/legalcode) · [署名及变动说明](../native/NOTICE.md) · [上游许可声明](https://github.com/jlcodes99/cockpit-tools/blob/3b8ad24d63a8f141fc6739b007a1ac663453a84b/README.md)

构建器从固定提交 `3b8ad24d63a8f141fc6739b007a1ac663453a84b`（标签 `v1.6.1`）取得四个原始文件，验证各自的 Git blob ID 和 SHA-256 后写入 Cargo 的构建目录。适配器新增标签计划执行、写入授权和变更回读等逻辑。上游文件保持原始字节。[构建清单](../native/build.rs) · [Cockpit Tools 固定版本源码](https://github.com/jlcodes99/cockpit-tools/tree/3b8ad24d63a8f141fc6739b007a1ac663453a84b)
