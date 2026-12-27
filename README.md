<div align="center">

# Cockpit 账号自动评估面板

**从本机 Cockpit 日志看清哪些账号近期稳定、哪些需要复测，以及每条标签建议的依据。**

[![面板许可](https://img.shields.io/badge/panel-MIT-3b82f6?style=flat-square)](LICENSE)
[![适配器许可](https://img.shields.io/badge/adapter-CC_BY--NC--SA_4.0-f59e0b?style=flat-square)](native/NOTICE.md)
[![CI](https://github.com/sky20161212/cockpit-review-panel/actions/workflows/ci.yml/badge.svg)](https://github.com/sky20161212/cockpit-review-panel/actions/workflows/ci.yml)
[![GitHub 云端构建](https://github.com/sky20161212/cockpit-review-panel/actions/workflows/release.yml/badge.svg)](https://github.com/sky20161212/cockpit-review-panel/actions/workflows/release.yml)
[![Release](https://img.shields.io/github/v/release/sky20161212/cockpit-review-panel?style=flat-square)](https://github.com/sky20161212/cockpit-review-panel/releases/latest)
[![Windows x64](https://img.shields.io/badge/Windows-x64-0ea5e9?style=flat-square)](#环境要求)

5 小时同档首发 · 24 小时可靠性分级 · 7 天趋势 · 默认匿名只读 · Windows 单 EXE

[下载最新版](https://github.com/sky20161212/cockpit-review-panel/releases/latest/download/cockpit-review-panel-windows-x64.exe) · [按标签导出邮箱](#按标签导出邮箱) · [核心功能](#核心功能) · [评估方案](#评估方案) · [快速开始](#快速开始) · [使用说明](#使用说明) · [常见问题](#常见问题)

</div>

---

> ### 🚀 小白两步上手
>
> 1. 从 [Releases](https://github.com/sky20161212/cockpit-review-panel/releases/latest) 下载 **[cockpit-review-panel-windows-x64.exe](https://github.com/sky20161212/cockpit-review-panel/releases/latest/download/cockpit-review-panel-windows-x64.exe)**。只需一个文件，无需安装 Python 或 Rust。
> 2. 已在本机使用 Cockpit Tools 的用户，双击后在浏览器点 **只读评估**。没有本机数据也能用 PowerShell 运行 `.\cockpit-review-panel-windows-x64.exe --demo`，查看 8 个虚构账号的交互报告。
>
> 只想取邮箱清单时，打开 **按标签导出邮箱**，无需先评估。也可以直接运行 `.\cockpit-review-panel-windows-x64.exe --tag-emails`。

真实评估需要当前 Windows 用户的 Cockpit Tools、CLI 和 Codex API 服务日志。EXE 内含独立的原生适配器，适用 [CC BY-NC-SA 4.0 非商业许可](native/NOTICE.md)。原创面板采用 [MIT](LICENSE)。

![合成数据演示，展示请求趋势、风险提醒、额度及账号明细](docs/images/overview.png)

## 核心功能

| 页面 | 可以核对什么 |
| --- | --- |
| 总览、账号 | 24 小时请求结果、失败数、满载尝试、最近 7 天趋势和逐户明细 |
| 模型诊断 | 按模型和推理档位对比，区分首发账号与最后完成请求的账号 |
| 授权、空间 | 授权异常、恢复证据、到期时间和不同订阅空间的请求表现 |
| 登录与补授权 | 自行导入账号清单，匹配当前需重新授权账号，逐个浏览器登录并下载授权 JSON |
| 标签 | 对照当前标签和建议，查看判断依据、选中预览、确认写入、回读和可用的回滚记录 |
| 调度 | 核对服务池、暂停状态、五小时和周额度、配置下限及闲置账号 |
| 历史、设置 | 对比快照、调整分级阈值、设置定时评估与匿名提醒 |
| 导出 | 按当前真实标签导出邮箱 TXT，或明确确认后导出邮箱、密码、2FA 三列资料。也可按快照生成默认匿名的 Excel |

## 登录与补授权

打开工具栏或「授权」页的 **登录与补授权**，导入自己的 UTF-8 TXT / CSV，或粘贴清单。Cockpit 中只存了邮箱也能使用，登录资料由清单提供，按邮箱匹配。

```text
first@example.invalid,示例密码,此处填写真实2FA密钥
second@example.invalid,示例密码
third@example.invalid
```

以上为格式示意，2FA 列应填写账号实际的 Base32 密钥或 `otpauth://totp/` 链接。也支持 `----`、竖线和 Tab 分隔；CSV 内含分隔符的密码请使用双引号。密码空格和空列保留，重复邮箱资料冲突时停止导入。每批最多 2000 个账号、200 KB；只有邮箱的账号可以在浏览器中手动登录。

1. **导入清单**。默认仅当前程序内存保存；勾选「加密保存到本机」后，用当前 Windows 用户的 DPAPI 保存。重新导入会替换当前清单，未勾选保存时也会清除旧保存文件。
2. **选择范围并预览**。「仅补授权」复用本机原生适配器的明确授权异常状态；「清单内全部账号」支持首次批量登录。预览与进度仅显示匿名编号，启动前再次核对范围。
3. **确认开始登录**。使用系统 Chrome 或 Edge，每个账号独立会话，按顺序处理。有密码和 2FA 密钥时自动填写；人机验证、邮箱、短信或未提供的登录因素由你在弹出的浏览器中完成。每个账号最长等待 10 分钟，可取消批次。
4. **下载授权 JSON 并导入 Cockpit**。仅打包本次成功账号。脚本不会自动写入 Cockpit；导入后再到「授权」页核验恢复，原有清标与评级流程保持独立。

关闭弹窗后本机任务继续，重新打开可查看进度；退出程序后未下载的授权结果不保留。密码、2FA 和 Token 不进入评估历史或任务日志。下载的 JSON 包含可用授权凭证，请妥善保管。本机 1455 端口须空闲，可先关闭 Cockpit 的「添加账号」窗口；系统未安装 Chrome/Edge 时会明确提示，不会自动下载浏览器。

实现参考 [Codex 的本地 OAuth 回调流程](https://github.com/openai/codex/blob/main/codex-rs/login/src/server.rs)，使用标准 PKCE 和 `state`，只向指定的 HTTPS 登录页面填写资料，并核对授权返回邮箱。附带分享包未声明许可证，本功能按流程重新实现，未直接纳入其源码。

## 按标签导出邮箱

1. 在面板上方点 **按标签导出邮箱**。确认周围环境适合显示自定义标签名后，点 **查看本机真实标签**。
2. 勾选一个或多个标签（最多 100 个），可包含 **（无标签账号）**；多个标签取并集，同一账号带有多个所选标签也只计一次。再选择 **全部邮箱域名**，或勾选一个或多个后缀（最多 100 个），例如同时选择 **@outlook.com** 和 **@hotmail.com**。后缀按完整域名匹配并忽略大小写，不会混入子域名或相似后缀。清空后缀后需要重新选择才能导出。
3. 点 **核对所选范围**，查看合并后的账号数、去重邮箱数和跳过的记录。这里使用 Cockpit 当前已导入的 Codex 账号，包含池外账号，与评估快照、页面筛选和建议标签相互独立。重叠标签人数不会简单相加。
4. 选择 **仅邮箱** 或 **邮箱----密码----2FA密钥**，勾选对应确认后点 **下载 TXT**。默认仅邮箱，文件名为 `cockpit-emails-日期-时间-微秒.txt`；三列资料以 `cockpit-accounts-` 开头。文件名使用北京时间，两个格式均为 UTF-8，每个账号一行。下载后显示导出行数，三列资料还显示密码、2FA 的空列数量。

两种 TXT 格式都先合并所选标签，再保留命中任一所选域名的账号，最后按邮箱忽略大小写去重。切换标签或域名需重新核对，切换格式也会清除下载确认。刷新列表会保留仍然存在的标签与域名，同时清除旧确认；消失的选择会有提示。所选后缀全部消失时保持空选，不会自动扩大到全部邮箱。名册变化、资料冲突、格式不支持或读取超时会显示对应提示，失败后须刷新并重新确认。导出前后都会核对所选账号范围，API Key 配置和无效邮箱不会导出。

![合成示例，四个账号中跳过一个 API Key 和一个重复地址，得到两个邮箱](docs/images/tag-emails.png)

![三列账号资料导出，使用合成数据展示，预览中不显示密码或密钥](docs/images/tag-credentials.png)

预览只显示标签名称、邮箱域名和数量。三列格式通过原生适配器读取该账号在 Cockpit 中**已保存的密码和 2FA 密钥**，不会从 OAuth 令牌推导密码，也不会读取独立的 2FA 保管箱。未保存的字段留空，例如 `demo@example.invalid--------`。仅 OAuth 登录的账号可能没有这两个字段。

```text
demo@example.invalid----示例密码----示例2FA密钥
```

邮箱忽略大小写去重；三列资料仅在重复邮箱的密码和 2FA 完全一致时合并，有冲突就停止整批导出。字段含换行、控制字符或 `----` 分隔符，或邮箱、密码以 `-` 结尾时会停止，避免分隔符歧义；这些情况请使用 Cockpit 原生导出格式。密码原有空格会保留。

三列文件包含明文登录资料，请妥善保管。资料仅在确认后的本机下载请求中读取，不进入普通面板数据、评估历史或任务日志；下载在内存中生成，不额外保存服务器副本。切换格式或重新打开窗口后需要重新确认，导出不需要开启标签写入。

**单独核验授权恢复** 需要用 `--allow-write` 启动。只勾选一个“需要重新授权”或“需要重新导入”标签且域名为“全部邮箱域名”时，可以另行确认核验并清理这一个标签。多选标签或选择具体域名时仅提供导出，避免将筛选范围误认为清理范围。核验可能通过 Cockpit 刷新额度，证据不足时保留原标签。操作不会同步其他评级。下载 TXT 本身不会改动标签。

源码命令行也支持 `python export-cockpit-tag-emails.py --tag "标签名" --domain outlook.com --output-dir "导出目录"`。省略 `--domain` 时保留原有全部域名行为，也可与 `--untagged` 配合。

源码版也可以按精确标签名导出。下列命令各自独立，指定导出目标会直接写入本机文件，请妥善保管。省略 `--output-dir` 时默认保存在桌面的 `Cockpit标签导出` 目录。

```powershell
python export-cockpit-tag-emails.py --list-tags
python export-cockpit-tag-emails.py --tag "优先复测" --output-dir .\exports
python export-cockpit-tag-emails.py --untagged --output-dir .\exports
# 导出登录资料，需显式确认明文保存
python export-cockpit-tag-emails.py --tag "优先复测" --format credentials --confirm-sensitive-export --output-dir .\exports
```

## 评估方案

假设请求先发给 A，遇到满载后由 B 成功完成。**近 5 小时**的同档首发统计给 A 记一次首发和一次首次满载，**近 24 小时**的最终统计给 B 记一次成功。两个视角能解释为什么总体成功率高，某些账号却经常遇到满载。

固定对照档为 `gpt-6.3-astra / xhigh`。面板按顺序判断 **暂缓使用 → 优先复测 → 待评估 → 正常使用 → 观察使用**。风险规则先于样本量判断。例如，同档 40 次失败 2 次达到默认 5% 复测线，即使不足 50 次也会建议复测。无风险触发时，同档请求全部取消会保留为“待评估”。其他模型仍有独立统计。

授权异常单独处理。首发诊断有缺口且可能改变分级时，面板保留统计并锁定标签提交。五小时余额按配置下限与 20% 中较高者初筛，仅提示差额。面板不自动修改额度下限、路由或服务成员。

[查看完整算法、默认阈值、五个手算示例和源码对应表 →](docs/METHOD.md)

## 整体架构

```text
Cockpit CLI + 本机 SQLite 日志 + 原生适配器
                    ↓
       请求归属、额度与授权状态核对
                    ↓
        分级建议 → 本地历史与匿名视图
                    ├── 浏览器面板、离线报告、Excel
                    └── 显式开启写入 → 确认 → 逐项写入并回读
```

## 环境要求

| 使用场景 | 需要准备 |
| --- | --- |
| 查看合成演示 | Windows 10/11 x64、现代浏览器、Release 单 EXE |
| 按标签下载邮箱 TXT | 本机 Cockpit CLI 和已导入的 Codex 账号，无需 Excel 或 API 服务日志 |
| 下载邮箱、密码、2FA 三列 TXT | 另需新版原生适配器（单 EXE 已包含）及 Cockpit 账号中保存的对应字段；缺失字段为空 |
| 评估本机账号 | [Cockpit Tools](https://github.com/jlcodes99/cockpit-tools) 及其 CLI，已生成本机 Codex API 服务日志。适配器按 1.6.x 的数据格式实现 |
| 导出 Excel | 当前用户可启动的桌面版 Microsoft Excel |
| 从源码运行 | Windows x64、Python 3.10+ 和下列依赖。真实评估还需构建 [Rust 适配器](docs/NATIVE.md) |

## 快速开始

### 方式 A · Windows 单 EXE

双击后自动打开本机面板。同一版本、同一权限模式重复打开时复用已有面板。首次启动会在 `%LOCALAPPDATA%\CockpitReviewPanel\runtime\` 展开运行环境，后续启动会核验缓存。

**从旧版升级** 时，如已启用定时任务，建议先在旧版“设置”中关闭，再到新版重新设置。新版成功保存新定时计划后，旧版计划将失去执行授权，Windows 中可能保留原任务登记。保存新版计划前，原任务仍按旧设置运行。如需定时同步，请在新版以 `--allow-write` 启动并重新确认。

在下载目录打开 PowerShell，按需要选择一条命令。

```powershell
# 无需 Cockpit，直接打开合成数据演示
.\cockpit-review-panel-windows-x64.exe --demo

# 将演示另存为一个新文件
.\cockpit-review-panel-windows-x64.exe --demo --output ".\示例报告.html"

# 自检结束后打印退出码，0 表示通过
(Start-Process .\cockpit-review-panel-windows-x64.exe -ArgumentList '--self-test' -Wait -PassThru).ExitCode
```

### 方式 B · Python 源码

```powershell
git clone https://github.com/sky20161212/cockpit-review-panel.git
cd cockpit-review-panel
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe cockpit-review-panel.py demo
```

准备好 [Rust MSVC 工具链和 Windows SDK](docs/NATIVE.md) 后，在同一目录运行以下命令即可评估真实数据。

```powershell
cargo build --release --locked --manifest-path native/Cargo.toml
.\.venv\Scripts\python.exe cockpit-review-panel.py serve
```

## 使用说明

页面左上角区分软件版本 **v0.6.4** 与评估方案 **V2**。点击 **检查环境** 可查看 Cockpit 连接与原生适配器状态，无需先评估；它只调用连接诊断与能力查询，不读取账号资料。缺少组件、连接断开、超时或适配器不兼容会分别提示，可修复后重新检查。后台预检失败会显示具体阶段和 `verification_failed`，并附匿名诊断覆盖数；这类失败只保留评估快照，不会写入标签。自动评估启动 Cockpit CLI 和统计子进程时使用隐藏窗口标志，不会弹出黑色控制台抢占输入焦点。

1. 点 **只读评估**，先看总览的异常提醒，再到“账号”或“模型诊断”核对分母和时间窗。
2. 到“标签”查看变更原因。需要更新时，点击 **开启标签写入** 并确认，或使用下方命令。勾选提交只处理选中项，**评估并同步标签** 会重新核验全部订阅账号，需另行确认。
3. 在“设置”可启用每 1、3、6、12 或 24 小时的完整评估。后台同步默认关闭，必须另行勾选并确认。同步启用后，每 **5 分钟**轻量核验带授权标签的账号；确认恢复后清标并重新评级。**关闭浏览器后仍会执行**，可在设置页停用。电脑需开机、当前用户已登录且 Cockpit 可用；错过执行点后补一轮，不唤醒电脑。
4. 设置页显示下次完整评估、下次授权核验和最近成功时间。只读窗口调整频率或提醒会保留原有同步授权。后台失败会显示具体阶段、已确认数量和待核实数量；未知数量显示为“—”。
5. 如果上次清标中断，到“授权”点击 **核对未完成清标**。预览后确认，程序会重新核验当前名册和授权证据、生成新计划。证据不足者保留标签及待核实记录。

```powershell
.\cockpit-review-panel-windows-x64.exe --allow-write
```

手动写入权限仅限本次进程。授权恢复证据不足时，全量同步可能通过 Cockpit 刷新额度。全量同步保留自定义标签和“需要重新导入”。批量变更按账号逐一完成，遇到冲突时请先只读复核，部分变更无法自动回滚。

## 常见问题

**为什么运行后没有账号？**

首次打开请先点“只读评估”。确认同一 Windows 用户已启用 Cockpit 的 Codex API 服务且产生了请求日志。在 Cockpit 设置中安装 CLI，或将环境变量 `COCKPIT_CLI` 指向可信 CLI 的绝对路径后重启面板。

**为什么出现很多“待评估”？**

默认要求 24 小时内至少 50 次固定同档请求才能进入常规正常或观察分级。使用其他模型时，可在“模型诊断”查看对应分档。建议同时核对日志覆盖与授权状态。

**为什么无法提交标签？**

检查右上角是否仍显示“本机只读”。历史记录、超过 15 分钟的预览、影响分级的首发缺口或已变化的账号状态均可能限制写入。重新只读评估后再核对提示。

**如何校验下载？**

从同一 [Release](https://github.com/sky20161212/cockpit-review-panel/releases/latest) 取得 `SHA256SUMS.txt`，将其中的值与 `(Get-FileHash .\cockpit-review-panel-windows-x64.exe -Algorithm SHA256).Hash` 对照。

## 安全与隐私

- 服务仅监听 `127.0.0.1` 的随机端口。API 会校验来源、Host 和会话令牌。请勿分享带有会话片段的完整地址。
- 只读指不修改 Cockpit 账号及服务配置。评估仍会在 `%LOCALAPPDATA%\CockpitReviewPanel\data\` 保存历史，主要身份快照受当前 Windows 用户的 DPAPI 保护。跨进程临时文件可能含明文标识，异常退出时可能残留。
- 页面默认匿名，显示身份和带身份导出需分别确认。请勿公开本机数据目录、原始日志、名册、带身份报表或真实账号截图。反馈问题时优先使用合成演示。

## 目录结构

```text
cockpit-review-panel/
├── cockpit-review-panel.py         # 本机服务、评估和导出入口
├── cockpit_review_panel/           # 浏览器界面、指标、隐私、调度、标签操作
├── cockpit-service-reliability.py  # 请求归属与首发诊断
├── plan-cockpit-member-labels.py   # 分级、预检和变更计划
├── export-cockpit-tag-emails.py    # 标签计数、邮箱与三列资料 TXT
├── demo-cockpit-review.py          # 合成数据与离线报告
├── tests/                          # 隔离测试
├── native/                         # 独立的 Rust 标签适配器
├── launcher/                       # Windows 图形启动器
├── scripts/                        # 打包、依赖许可和 EXE 验收
└── .github/workflows/              # 云端测试与发布
```

## 开发与测试

在装好依赖的 Python 环境中运行以下命令。合成测试无需真实账号。根目录的 `test-cockpit-review-panel.py` 用于已有真实快照的本机验收，单独运行。

```powershell
python -m unittest discover -s tests -v
python cockpit-review-panel.py self-test
cargo fmt --check --manifest-path native/Cargo.toml
```

推送版本标签后，GitHub Actions 在 Windows 上构建 EXE，用隔离用户目录测试启动、读写开关、离线报告，以及“上游格式合成账号库 → 包内真实适配器 → 本机下载接口”的完整导出流程，验证读取前后账号文件未改变。生成合成账号的工具仅在测试构建中启用，不随 EXE 分发。校验文件摘要后创建 Release。[本地复现与发布流程](docs/BUILD.md)

## 第三方组件与许可

原创面板和启动器采用 [MIT](LICENSE)。独立原生适配器使用 jlcodes99 及贡献者的 Cockpit Tools v1.6.1 存储模块，采用 [CC BY-NC-SA 4.0](native/NOTICE.md)。分发的单 EXE 包含该组件，使用或再分发时须遵守其署名、非商业与相同方式共享条款。其他组件适用各自的许可证，详见 [适配器说明](docs/NATIVE.md) 和 [依赖声明](native/THIRD_PARTY_LICENSES.txt)。

## 免责声明

仅用于自己拥有或获授权管理的账号。评级描述本机已记录的请求表现，不能保证未来可用性或确定故障原因。请在写入前核对变更范围并遵守相关服务条款。
