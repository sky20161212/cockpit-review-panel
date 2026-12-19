# 原生标签适配器许可与署名

原生适配器源码及包含上游模块的构建产物采用 **Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International (CC BY-NC-SA 4.0)**。使用和分享须保留署名，遵守非商业性使用限制，共享改编作品时采用相同许可。需要商业授权请联系上游权利人。[许可全文](https://creativecommons.org/licenses/by-nc-sa/4.0/legalcode)

**上游作品**为 jlcodes（GitHub 用户 jlcodes99）及 Cockpit Tools 项目贡献者开发的 Cockpit Tools v1.6.1，提交为 `3b8ad24d63a8f141fc6739b007a1ac663453a84b`。原仓库 README 说明了许可条件，Cargo 清单列出了作者和 SPDX 许可标识。[原始项目](https://github.com/jlcodes99/cockpit-tools/tree/3b8ad24d63a8f141fc6739b007a1ac663453a84b) · [上游许可声明](https://github.com/jlcodes99/cockpit-tools/blob/3b8ad24d63a8f141fc6739b007a1ac663453a84b/README.md) · [作者及许可元数据](https://github.com/jlcodes99/cockpit-tools/blob/3b8ad24d63a8f141fc6739b007a1ac663453a84b/src-tauri/Cargo.toml)

**适配内容**由本面板项目提供。构建时按原始字节引入上游的 `atomic_write.rs`、`account_file_crypto.rs`、`epoch_time.rs` 和 `secure_account_storage.rs`，适配器增加了命令行、标签计划校验、写入开关、回读核对、显式确认后的所选账号资料导出、版本与能力查询、固定错误码和合成自测。独立合成账号生成器只供完整流程测试，不随 Windows 单 EXE 分发。四个模块的具体路径与校验值见 `native/build.rs`。其他 Rust crate 各自适用其原有许可。独立面板代码的许可见仓库根目录。
