# Windows x64 构建与发布

## 本地复现

在仓库根目录打开 PowerShell 7。构建机需要 64 位 Windows、Python 3.10 或更高版本、[Rust MSVC 工具链与 Windows SDK](NATIVE.md)，以及随 .NET Framework 4.x 安装的 64 位 C# 编译器。主机 Python 只用标准库，程序运行时使用 EXE 自带的 CPython 3.13.17。请选择新的构建目录和输出目录。

```powershell
cargo build --release --locked --manifest-path native/Cargo.toml
./native/target/release/cockpit-tag-review.exe selftest
./scripts/collect-cockpit-native-licenses.ps1 -Manifest native/Cargo.lock -Output native/THIRD_PARTY_LICENSES.txt
python scripts/build-cockpit-panel-payload.py --repo . --downloads build/downloads --native native/target/release/cockpit-tag-review.exe --output build/payload.zip
./launcher/build.ps1 -Archive build/payload.zip -OutputDir dist
cargo build --release --locked --manifest-path native/Cargo.toml --features test-fixtures --bin cockpit-test-fixture
python scripts/test-cockpit-panel-exe.py --exe dist/cockpit-review-panel-windows-x64.exe --fixture-writer native/target/release/cockpit-test-fixture.exe
```

构建器从官方源下载下表中的文件，校验 SHA-256，再运行嵌入解释器验证 COM、DPAPI、SQLite 和 lxml 的导入，并通过 Playwright 同步 API 与其自带的 Node.js 驱动握手。后续构建可以复用已校验的下载缓存。[Python 3.13.17](https://www.python.org/downloads/release/python-31317/) · [pywin32 312](https://pypi.org/project/pywin32/312/#files) · [lxml 6.2.1](https://pypi.org/project/lxml/6.2.1/#files) · [Playwright 1.66.1](https://pypi.org/project/playwright/1.66.1/#files) · [greenlet 3.5.6](https://pypi.org/project/greenlet/3.5.6/#files)

Playwright 1.66.1 的运行依赖为 `greenlet>=3.1.1,<4.0.0`。构建和驱动探测均不下载或启动浏览器。重新授权使用已安装的 Google Chrome 或 Microsoft Edge。[Playwright 上游构建配置](https://github.com/microsoft/playwright-python/blob/fd003768bd6f407ff2a9b9625df072d759031af7/pyproject.toml#L12-L18) · [Playwright 浏览器支持](https://playwright.dev/python/docs/browsers#google-chrome--microsoft-edge)

| x64 输入 | SHA-256 |
| --- | --- |
| python-3.13.17-embed-amd64.zip | `9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38` |
| pywin32-312-cp313-cp313-win_amd64.whl | `c53e878d15a1c44788082bfe712a905433473aa38f86375b7cf8b45e3acbaaf9` |
| lxml-6.2.1-cp313-cp313-win_amd64.whl | `312dcab1b25318de631490c7ba849bf4fcaa93715a3f79ac1ef05c4f2835a368` |
| playwright-1.66.1-py3-none-win_amd64.whl | `da81808829484d9986f571d8cf85781d12e9d747e44a77c2bc2abd5ae13e31db` |
| greenlet-3.5.6-cp313-cp313-win_amd64.whl | `5b602b4201b965a8354d74e232364a66ff243dd142e350d035f46169bb36e13d` |

应用载荷包含根目录的正式 Python 脚本、`cockpit_review_panel/` 的源码与静态资源、项目许可证。CPython 许可证位于 `runtime/LICENSE.txt`。wheel 的许可证保留在 `runtime/Lib/site-packages/*dist-info/licenses/`，Playwright 驱动的许可证及第三方署名随驱动保存在 `runtime/Lib/site-packages/playwright/driver/`。嵌入解释器从 `python313._pth` 读取自己的模块目录，pywin32 的两个系统 DLL 随解释器一起加载。

内置的独立标签适配器使用 Rust stable MSVC 工具链编译，与主程序并列存放。适配器依赖的第三方 crate 许可和上游署名随源码记录在 native/THIRD_PARTY_LICENSES.txt、native/NOTICE.md。上游模块的版本、许可署名和适配变更记录随载荷提供。[适配器构建及依赖](NATIVE.md) · [适配器署名与许可](../native/NOTICE.md)

## 运行和自查

双击 EXE 后，启动器验证内嵌 ZIP 的 SHA-256，在 `%LOCALAPPDATA%\CockpitReviewPanel\runtime\<ZIP 的 SHA-256>\` 中释放文件，通过 `pythonw.exe` 打开本机面板。每次启动都检查缓存的完整文件清单和每个文件的 SHA-256。普通文件缺失、内容变化或夹入额外文件时，原目录保留为 `<SHA-256>.invalid-<随机串>`，启动器验证新副本后启动。遇到重解析点或目录被占用时，请关闭面板，检查该版本目录后重试。子进程可通过 `COCKPIT_REVIEW_LAUNCHER` 获取运行中的 EXE 绝对路径。

| 启动参数 | 行为 |
| --- | --- |
| 双击或无参数 | 以默认只读权限打开面板；复用同版本同权限的已有实例 |
| `--tag-emails` | 直接打开按标签导出邮箱的说明窗口，点击查看后才读取标签 |
| `--tag-emails --allow-write` | 在导出窗口允许另行确认授权恢复核验及单标签清理 |
| `--allow-write` | 显式打开或复用允许标签写入的面板；也可在页面点“开启标签写入” |
| `--demo` | 打开合成数据演示 |
| `--demo --output "示例 报告.html"` | 将合成演示保存到指定的新文件 |
| `--self-test` | 运行自检，通过时退出码为 0 |

PowerShell 脚本可使用 `Start-Process -Wait -PassThru` 获取图形子系统 EXE 的退出码。真实数据评估需要本机 Cockpit，Excel 导出需要桌面版 Microsoft Excel。

## 云端 Release

推送形如 `v2.0.0` 的 Git 标签，或在 GitHub Actions 的 **Windows release → Run workflow** 中填写一个已有标签。手工触发会检出输入标签对应的提交。Windows runner 先运行合成回归和 Python 自检，再构建单 EXE，在隔离的模拟用户目录中运行 EXE 自检、缓存修复和离线 HTML 核验。构建任务只有仓库读取权限。

发布任务复核远端标签的提交和可执行文件的 SHA-256，读取同一提交的 `docs/RELEASE.md` 作为正文。下载附件为 `cockpit-review-panel-windows-x64.exe` 和 `SHA256SUMS.txt`。GitHub 还会自动显示由标签生成的源码归档。发布任务使用该次工作流的 `GITHUB_TOKEN` 和仓库内容写权限。如仓库策略限制该权限，发布任务会报告 GitHub 错误。[GitHub CLI Release 创建命令](https://cli.github.com/manual/gh_release_create)

发布验收必须传入 `--fixture-writer`，以覆盖包内真实适配器对上游格式合成账号的读取、身份不一致拦截，以及读取前后文件不变。仍保留模拟响应的错误分支测试。可选 `--ui-output <目录>` 会额外使用本机 Chrome 和 Playwright 检查下载文件、完整度提示、刷新后选择及环境面板；云端不要求安装浏览器依赖。夹具程序只供测试，打包器仅接收正式适配器。

下载后可在文件所在目录执行 `Get-FileHash -Algorithm SHA256 ./cockpit-review-panel-windows-x64.exe`，对照同一 Release 的 `SHA256SUMS.txt`。
