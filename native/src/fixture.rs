//! Test-only synthetic profile writer. Never included in the delivered payload.
#![allow(dead_code)]
use serde_json::json;
use std::{
    fs,
    path::{Path, PathBuf},
    sync::OnceLock,
};
static ROOT: OnceLock<PathBuf> = OnceLock::new();
fn root() -> &'static Path {
    ROOT.get().expect("fixture root")
}
mod modules {
    include!(concat!(env!("OUT_DIR"), "/upstream.rs"));
    pub mod account {
        pub fn get_data_dir() -> Result<std::path::PathBuf, String> {
            Ok(crate::root().to_owned())
        }
    }
    pub mod logger {
        pub fn log_warn(_: &str) {}
    }
    pub mod windows_operation {
        pub fn format_permission_io_error(
            _: &str,
            _: &str,
            _: &str,
            _: &std::io::Error,
        ) -> Option<String> {
            None
        }
    }
}
fn run() -> Result<(), String> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.len() != 2 || args[0] != "prepare" {
        return Err("Expected prepare <new-profile-directory>".into());
    }
    let requested = PathBuf::from(&args[1]);
    if !requested.is_absolute() || requested.exists() {
        return Err("A new absolute directory is required".into());
    }
    let parent = requested
        .parent()
        .ok_or("No parent directory")?
        .canonicalize()
        .map_err(|_| "Parent missing")?;
    let target = parent.join(requested.file_name().ok_or("Missing directory name")?);
    // create_dir is atomic and fails if another process creates the target.
    fs::create_dir(&target).map_err(|_| "Cannot create new synthetic profile")?;
    let vault = target.join(".cockpit_tools");
    fs::create_dir(&vault).map_err(|_| "Cannot create synthetic vault")?;
    fs::create_dir(vault.join("codex_accounts")).map_err(|_| "Cannot create synthetic accounts")?;
    ROOT.set(vault).map_err(|_| "Duplicate initialization")?;
    let mut roster = Vec::new();
    for (index, name) in ["alpha", "beta", "ALPHA", "skip"].iter().enumerate() {
        let id = format!("codex_{:032x}", index + 1);
        let email = format!("{name}@example.invalid");
        let tags = if index == 0 {
            vec!["示例分组", "需要重新授权"]
        } else {
            vec!["示例分组"]
        };
        let plan = if index == 3 { "API_KEY" } else { "Plus" };
        let account = json!({"id":id,"email":email,"tags":tags,"plan_type":plan,
            "auth_mode":if index==3 {"apikey"} else {"oauth"},
            "token_source_mode":"managed","token_generation":1,
            "account_password":if index==0 || index==2 {Some("synthetic-password-密码")} else {None},
            "two_factor_secret":if index==0 || index==2 {Some("SYNTHETICFACTOR")} else {None},
            "tokens":{"access_token":"SYNTHETIC-NEVER-EXPORT-TOKEN"}});
        let encoded = modules::secure_account_storage::serialize_account_file("codex", &account)
            .map_err(|_| "Cannot encode synthetic account")?;
        fs::write(
            root().join("codex_accounts").join(format!("{id}.json")),
            encoded,
        )
        .map_err(|_| "Cannot save synthetic account")?;
        roster.push(json!({"id":id,"email":email,"tags":tags,"plan":plan}));
    }
    fs::write(target.join("synthetic.json"), json!(roster).to_string())
        .map_err(|_| "Cannot save synthetic roster")?;
    println!("{}", json!({"synthetic":true,"accounts":4}));
    Ok(())
}
fn main() {
    std::panic::set_hook(Box::new(|_| eprintln!("Synthetic fixture failed")));
    if let Err(message) = run() {
        eprintln!("{message}");
        std::process::exit(1);
    }
}
