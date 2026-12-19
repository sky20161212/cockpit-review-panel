use sha2::{Digest, Sha256};
use std::{env, fmt::Write as _, fs, path::PathBuf, process::Command};

const COMMIT: &str = "3b8ad24d63a8f141fc6739b007a1ac663453a84b";
const REPOSITORY: &str = "https://raw.githubusercontent.com/jlcodes99/cockpit-tools";

// These are the four complete upstream modules needed for the encrypted local
// account format. They are downloaded into Cargo's OUT_DIR only, never into
// this repository, and both Git blob and SHA-256 digests are checked.
const MODULES: &[(&str, &str, &str, &str)] = &[
    (
        "atomic_write.rs",
        "src-tauri/src/modules/atomic_write.rs",
        "d17cb290ef22adf2243de9079367f52cdaa06d4e",
        "d83dd040b33e9fa96fe0e3677390b389d7d9f9047719d1938bf76810b5b41ea0",
    ),
    (
        "account_file_crypto.rs",
        "crates/cockpit-core/src/modules/account_file_crypto.rs",
        "c2aacc3210c8ade8119921168a927126066dc007",
        "ac6c97ce65c219cccddc6624653ac8b58a2bc36bce15837314a1bebcd2673da9",
    ),
    (
        "epoch_time.rs",
        "crates/cockpit-core/src/modules/epoch_time.rs",
        "1613b7c87e97879bd7d1c6277c4e423b7073c748",
        "08deca5f131350885616df570a70b453c7c15631d32e3d64c85c295e2dcd51fd",
    ),
    (
        "secure_account_storage.rs",
        "src-tauri/src/modules/secure_account_storage.rs",
        "7498283ad06e694889ec48659f1115b99aa19433",
        "e6a9f8a1c14ac3d82a020673f112761556a75c4ecd1009f34ea9b5d2af0f1ba0",
    ),
];

fn git_blob_sha(bytes: &[u8]) -> String {
    // Git object identifiers cover both a type/length header and the raw file.
    let mut context = ring::digest::Context::new(&ring::digest::SHA1_FOR_LEGACY_USE_ONLY);
    context.update(format!("blob {}\0", bytes.len()).as_bytes());
    context.update(bytes);
    let mut hex = String::with_capacity(40);
    for byte in context.finish().as_ref() {
        write!(&mut hex, "{byte:02x}").unwrap();
    }
    hex
}

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-env-changed=COCKPIT_REVIEW_UPSTREAM");
    let checkout = env::var_os("COCKPIT_REVIEW_UPSTREAM").map(PathBuf::from);
    let out = PathBuf::from(env::var_os("OUT_DIR").expect("OUT_DIR"));
    let mut declarations = String::new();
    for (name, path, expected_blob, expected_sha) in MODULES {
        let target = out.join(name);
        let bytes = if let Some(dir) = &checkout {
            let local = dir.join(path);
            println!("cargo:rerun-if-changed={}", local.display());
            fs::read(&local).unwrap_or_else(|err| panic!("{}: {err}", local.display()))
        } else if target.is_file() {
            fs::read(&target).expect("unable to read cached upstream module")
        } else {
            let url = format!("{REPOSITORY}/{COMMIT}/{path}");
            let response = Command::new("curl")
                .args([
                    "--disable",
                    "--proto",
                    "=https",
                    "--fail",
                    "--silent",
                    "--show-error",
                    "--max-time",
                    "90",
                    &url,
                ])
                .output()
                .expect("curl is required for downloading the pinned upstream modules");
            assert!(
                response.status.success(),
                "unable to fetch {url}; use COCKPIT_REVIEW_UPSTREAM for an offline checkout"
            );
            response.stdout
        };
        assert_eq!(
            git_blob_sha(&bytes),
            *expected_blob,
            "upstream Git blob mismatch for {name}"
        );
        let sha = format!("{:x}", Sha256::digest(&bytes));
        assert_eq!(sha, *expected_sha, "upstream SHA-256 mismatch for {name}");
        if fs::read(&target).ok().as_ref() != Some(&bytes) {
            fs::write(&target, bytes).expect("unable to cache verified upstream module");
        }
        println!("cargo:rerun-if-changed={}", target.display());
        let module = name.strip_suffix(".rs").unwrap();
        writeln!(&mut declarations, "#[path = {target:?}] pub mod {module};").unwrap();
    }
    fs::write(out.join("upstream.rs"), declarations).expect("unable to write module declarations");
}
