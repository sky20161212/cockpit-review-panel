//! 本地构建的标签适配器。账号原记录只在进程内交给 Cockpit 存储模块。
#![allow(dead_code)]
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::Read,
    path::{Path, PathBuf},
    sync::OnceLock,
};
static ROOT: OnceLock<PathBuf> = OnceLock::new();
type R<T> = Result<T, String>;
fn ok(b: bool, msg: &str) -> R<()> {
    if b {
        Ok(())
    } else {
        Err(msg.to_owned())
    }
}
fn root() -> &'static Path {
    ROOT.get().expect("未初始化目录")
}
mod modules {
    include!(concat!(env!("OUT_DIR"), "/upstream.rs"));
    pub fn backup(p: &std::path::Path) -> Result<std::path::PathBuf, String> {
        atomic_write::build_backup_path(p).map_err(|_| "备份路径异常".into())
    }
    pub mod account {
        pub fn get_data_dir() -> Result<std::path::PathBuf, String> {
            Ok(crate::root().to_owned())
        }
    }
    pub mod logger {
        pub fn log_warn(_: &str) {
            eprintln!("原生文件保存出现警告，需回读核查。");
        }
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
use modules::secure_account_storage as store;
fn valid_id(id: &str) -> bool {
    id.strip_prefix("codex_")
        .is_some_and(|s| s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()))
}
fn detail(id: &str) -> PathBuf {
    root().join("codex_accounts").join(format!("{id}.json"))
}
fn read_checked(p: &Path) -> R<String> {
    let m = fs::symlink_metadata(p).map_err(|_| "本机记录缺失")?;
    ok(
        m.file_type().is_file() && m.len() < 32 * 1024 * 1024,
        "非普通文件或超限",
    )?;
    fs::read_to_string(p).map_err(|_| "读取失败".into())
}
fn state(id: &str) -> R<Option<Value>> {
    let p = root()
        .join("codex_account_tombstones")
        .join(format!("{id}.json"));
    if !p.try_exists().map_err(|_| "无法核验状态")? {
        return Ok(None);
    }
    let v: Value = serde_json::from_str(&read_checked(&p)?).map_err(|_| "状态信息格式异常")?;
    ok(v["deleted"] == false, "已删除或停用，拒绝写入")?;
    Ok(Some(v))
}
fn tags(v: &Value) -> R<Vec<String>> {
    if v["tags"].is_null() {
        Ok(vec![])
    } else {
        serde_json::from_value(v["tags"].clone()).map_err(|_| "既有标签格式异常".into())
    }
}
fn read_item(id: &str) -> R<Value> {
    ok(valid_id(id), "账号标识格式异常")?;
    let raw = read_checked(&detail(id))?;
    let env: Value = serde_json::from_str(&raw).map_err(|_| "详情封装格式异常")?;
    ok(
        env["kind"] == "codex" && env["ciphertext"].is_string(),
        "仅操作原生加密 Codex 记录",
    )?;
    let v: Value =
        store::read_account_file_readonly(&detail(id), &store::local_vault_key_path(root()))
            .map_err(|_| "原生后台无法读取账号")?;
    ok(
        v["id"] == id && v["official_registration_id"].is_null(),
        "身份不符或只读成员",
    )?;
    if let Some(t) = state(id)? {
        ok(
            t["generation"].as_u64().is_some()
                && t["generation"].as_u64() == v["token_generation"].as_u64(),
            "账号版本不一致",
        )?;
    }
    if let Some(t) = v["last_switched_at"].as_i64() {
        ok(
            t == modules::epoch_time::epoch_seconds(t),
            "时间字段需升级，已跳过",
        )?
    }
    Ok(v)
}
const REAUTH: &str = "需要重新授权";
const REIMPORT: &str = "需要重新导入";
fn allowed_label(version: u32, t: &str) -> bool {
    matches!(t, "正常使用" | "暂缓使用")
        || (version == 2 && matches!(t, "观察使用" | "待评估" | "优先复测" | REAUTH))
}
fn requires_reauth(v: &Value) -> R<bool> {
    match v.get("requires_reauth") {
        None | Some(Value::Null) => Ok(false),
        Some(value) => value.as_bool().ok_or_else(|| "授权字段格式异常".into()),
    }
}
// Desktop 1.6.2 CodexAccount defaults auth_mode to oauth and token_source_mode
// to managed. The floor command separately checks membership and pool bindings.
fn floor_eligible(v: &Value) -> bool {
    let oauth = v
        .get("auth_mode")
        .is_none_or(|mode| mode.as_str() == Some("oauth"));
    let managed = v.get("token_source_mode").is_none_or(|mode| {
        mode.as_str()
            .is_some_and(|s| s.trim() != "chatgpt_web_session")
    });
    oauth && managed && v["agent_identity"].is_null() && v["official_registration_id"].is_null()
}
// Desktop CodexAccount deserializes an absent token_generation as u64::default.
// An explicit null or a malformed value is not a historical default.
fn token_generation(v: &Value) -> Option<u64> {
    v.get("token_generation").map_or(Some(0), Value::as_u64)
}
// Desktop 1.6.2 mark_token_chain_updated increments generation, writes time and
// managed mode, and clears both reauth markers. Legacy marker repair alone
// does not increment the generation. Current state needs a failure baseline.
fn recovery_candidate(v: &Value) -> bool {
    matches!(v.get("requires_reauth"), None | Some(Value::Bool(false)))
        && v["reauth_reason"].is_null()
        && v["authorization_status"].is_null()
        && v["authorizationStatus"].is_null()
        && floor_eligible(v)
        && v["token_source_mode"] == "managed"
        && token_generation(v).is_some_and(|g| g > 0)
        && v["token_updated_at"].as_i64().is_some_and(|t| t > 0)
        && v["tokens"]["access_token"]
            .as_str()
            .is_some_and(|s| !s.trim().is_empty())
}
fn prior_failed_generation(id: &str) -> Option<u64> {
    let bak = modules::backup(&detail(id)).ok()?;
    let raw = read_checked(&bak).ok()?;
    let envelope: Value = serde_json::from_str(&raw).ok()?;
    if envelope["kind"] != "codex" || !envelope["ciphertext"].is_string() {
        return None;
    }
    let prior: Value = store::deserialize_encrypted_snapshot(&raw).ok()?;
    if prior["id"] != id || prior["requires_reauth"] != true {
        return None;
    }
    token_generation(&prior)
}
fn generation_advanced(v: &Value, failed: Option<u64>) -> bool {
    matches!((token_generation(v),failed),(Some(live),Some(prior)) if live>prior)
}
fn fresh_quota(v: &Value, at: u64) -> bool {
    let now = chrono::Utc::now().timestamp().max(0) as u64;
    recovery_candidate(v)
        && at > 0
        && at <= now
        && now - at <= 120
        && v["usage_updated_at"].as_u64() == Some(at)
        && v["quota_error"].is_null()
        && v["quota"].is_object()
}
fn metadata(id: &str) -> R<Value> {
    let v = read_item(id)?;
    let candidate = recovery_candidate(&v);
    let recovered = candidate && generation_advanced(&v, prior_failed_generation(id));
    let status = if requires_reauth(&v)? {
        "still_required"
    } else if recovered {
        "backup_generation_advanced"
    } else {
        "insufficient_evidence"
    };
    let error = &v["quota_error"];
    let code = if error.is_null() {
        None
    } else {
        Some(match error["code"].as_str() {
            Some(
                c @ ("usage_limit_reached"
                | "rate_limit_exceeded"
                | "token_expired"
                | "invalid_grant"
                | "invalid_token"
                | "account_deactivated"
                | "refresh_token_reused"
                | "unauthorized"
                | "forbidden"),
            ) => c,
            _ => "other",
        })
    };
    Ok(
        json!({"id":id,"tags":tags(&v)?,"created_at":v["created_at"].as_i64(),
              "last_used":v["last_used"].as_i64(),"requires_reauth":requires_reauth(&v)?,
              "floor_eligible":floor_eligible(&v),
              "token_generation":token_generation(&v),"token_updated_at":v["token_updated_at"].as_i64().filter(|t|*t>0),
              "reauth_clear_candidate":candidate,"reauth_recovered":recovered,"reauth_recovery_status":status,
              "usage_updated_at":v["usage_updated_at"].as_u64(),
              "quota_refresh_ok":v["usage_updated_at"].as_u64().is_some_and(|at|fresh_quota(&v,at)),
              "has_reauth_reason":v["reauth_reason"].as_str().is_some_and(|s|!s.trim().is_empty()),
              "quota_error_code":code}),
    )
}
fn read_meta(content: &str) -> R<Value> {
    let ids: Vec<String> = serde_json::from_str(content).map_err(|_| "需要 JSON 账号 ID 数组")?;
    let unique: std::collections::HashSet<_> = ids.iter().collect();
    ok(
        unique.len() == ids.len() && ids.iter().all(|s| valid_id(s)),
        "账号标识非法或重复",
    )?;
    let rows = ids.iter().map(|id| metadata(id)).collect::<R<Vec<_>>>()?;
    Ok(json!({"rows":rows}))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CredentialRequest {
    id: String,
    email: String,
    tags: Vec<String>,
}
fn export_requests(content: &str) -> R<Vec<CredentialRequest>> {
    let rows: Vec<CredentialRequest> =
        serde_json::from_str(content).map_err(|_| "资料导出请求格式异常")?;
    let ids: std::collections::HashSet<_> = rows.iter().map(|r| &r.id).collect();
    ok(
        !rows.is_empty()
            && rows.len() <= 10000
            && ids.len() == rows.len()
            && rows
                .iter()
                .all(|r| valid_id(&r.id) && !r.email.trim().is_empty()),
        "资料导出账号标识或数量异常",
    )?;
    Ok(rows)
}
fn saved_field(v: &Value, names: &[&str]) -> R<Value> {
    let mut saved: Option<&Value> = None;
    for name in names {
        if let Some(value) = v.get(*name) {
            ok(value.is_null() || value.is_string(), "资料字段类型异常")?;
            if let Some(previous) = saved {
                ok(previous == value, "资料字段别名冲突")?;
            }
            saved = Some(value);
        }
    }
    Ok(saved.cloned().unwrap_or(Value::Null))
}
fn credential_projection(r: &CredentialRequest, v: &Value) -> R<Value> {
    let email = v["email"].as_str().ok_or("账号邮箱格式异常")?;
    ok(
        !email
            .chars()
            .any(|c| c.is_control() || c == '\u{2028}' || c == '\u{2029}'),
        "账号邮箱含控制字符",
    )?;
    let live: std::collections::BTreeSet<_> = tags(v)?
        .into_iter()
        .filter(|tag| !tag.trim().is_empty())
        .collect();
    let expected: std::collections::BTreeSet<_> = r.tags.iter().cloned().collect();
    ok(
        v["id"] == r.id
            && email.trim().to_lowercase() == r.email.to_lowercase()
            && live == expected,
        "账号邮箱或标签已变化",
    )?;
    ok(
        matches!(v.get("auth_mode"), None | Some(Value::String(_)))
            && v.get("auth_mode").is_none_or(|m| m == "oauth")
            && v["api_key"].is_null()
            && v["openai_api_key"].is_null()
            && !v["plan_type"]
                .as_str()
                .is_some_and(|s| s.eq_ignore_ascii_case("API_KEY")),
        "资料导出不支持此账号类型",
    )?;
    Ok(json!({"id":r.id,"email":r.email,
        "account_password":saved_field(v,&["account_password","accountPassword","password"] )?,
        "two_factor_secret":saved_field(v,&["two_factor_secret","twoFactorSecret","accountTwoFactorSecret"] )?}))
}
fn export_credentials(requests: &[CredentialRequest]) -> R<Value> {
    // Use the same supported read-only storage path as metadata. Only this
    // explicit command projects saved login fields; tokens are never returned.
    let rows = requests
        .iter()
        .map(|r| credential_projection(r, &read_item(&r.id)?))
        .collect::<R<Vec<_>>>()?;
    Ok(json!({"rows":rows}))
}
fn init_local() -> R<()> {
    let dir = PathBuf::from(std::env::var_os("USERPROFILE").ok_or("缺少用户目录")?)
        .join(".cockpit_tools");
    ok(
        dir.is_dir()
            && dir.join("codex_accounts").is_dir()
            && store::local_vault_key_path(&dir).is_file(),
        "本机 Cockpit 资料目录未确认",
    )?;
    ROOT.set(dir).map_err(|_| "重复初始化")?;
    Ok(())
}
fn next_tags(version: u32, from: &[String], label: &str) -> R<Vec<String>> {
    ok(allowed_label(version, label), "无效管理标签")?;
    let mut out: Vec<_> = from
        .iter()
        .filter(|i| !allowed_label(version, i))
        .cloned()
        .collect();
    out.push(label.to_string());
    ok(out.len() <= 10, "标签数量达到限制")?;
    Ok(out)
}
#[derive(Clone, Copy)]
enum AuthCheck {
    Managed(bool),
    Recovery(Option<u64>),
    FreshQuota(u64, u64),
}
impl AuthCheck {
    fn verify(self, id: &str, v: &Value) -> R<()> {
        match self {
            Self::Managed(expected) => ok(
                requires_reauth(v)? == expected,
                "账号授权状态与计划标签不符",
            ),
            Self::FreshQuota(at, generation) => ok(
                fresh_quota(v, at) && token_generation(v) == Some(generation),
                "官方配额成功回执已过期或当前授权代数不符",
            ),
            Self::Recovery(failed) => {
                ok(recovery_candidate(v), "当前账号未满足授权恢复条件")?;
                // A more recent observed failure supersedes an older baseline.
                let baseline = failed.max(prior_failed_generation(id));
                ok(
                    generation_advanced(v, baseline),
                    "缺少从已失效凭证代数更新的证据",
                )
            }
        }
    }
}
fn invoke(
    id: &str,
    original: &Value,
    after: &[String],
    auth: Option<AuthCheck>,
    pool: Option<&PoolSnapshot>,
) -> R<()> {
    ok(read_item(id)? == *original, "账号记录已变动")?;
    let mut proposed = original.clone();
    proposed["tags"] = json!(after);
    let path = detail(id);
    let live_state = state(id)?;
    // 由官方保存接口加账户锁，锁内再次核对完整记录，出现并发变化时一律中止。
    store::write_account_with_switch_time_check(&path, "codex", &proposed, |previous| {
        ok(
            previous == Some(original) && state(id)? == live_state,
            "记录已变动，拒绝覆盖",
        )?;
        if let Some(auth) = auth {
            auth.verify(id, original)?;
        }
        if let Some(pool) = pool {
            ok(&pool_snapshot()? == pool, "服务配置已变化")?;
        }
        ok(
            store::local_vault_key_path(root()).is_file(),
            "未找到原生存储",
        )?;
        Ok(())
    })
    .map_err(|_| "原生保存未确认，停止并回读")?;
    let actual = read_item(id)?;
    ok(actual == proposed, "保存后字段核对异常")?;
    let bak = modules::backup(&path)?;
    let prior: Value = store::deserialize_encrypted_snapshot(&read_checked(&bak)?)
        .map_err(|_| "加密备份回读失败")?;
    ok(&prior == original, "备份不匹配")?;
    Ok(())
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Row {
    row: usize,
    account_id: String,
    label: String,
    before: Vec<String>,
    after: Vec<String>,
    failed_generation: Option<u64>,
    evidence_source: Option<String>,
    verified_quota_at: Option<u64>,
    verified_generation: Option<u64>,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Plan {
    version: u32,
    rows: Vec<Row>,
    snapshot_pool: Option<PoolSnapshot>,
}
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct PoolSnapshot {
    config_sha256: String,
    enabled: bool,
    routing_strategy: String,
    gateway_mode: Option<String>,
    account_ids: Vec<String>,
    paused_account_ids: Vec<String>,
}
fn paused_ids<'de, D: serde::Deserializer<'de>>(de: D) -> Result<Vec<String>, D::Error> {
    Ok(Option::<Vec<String>>::deserialize(de)?.unwrap_or_default())
}
fn pool_snapshot() -> R<PoolSnapshot> {
    let f = read_checked(&root().join("codex_local_access.json"))?;
    #[derive(Deserialize, Serialize)]
    #[serde(rename_all = "camelCase")]
    struct Config {
        enabled: bool,
        routing_strategy: String,
        gateway_mode: Option<String>,
        account_ids: Vec<String>,
        #[serde(default, deserialize_with = "paused_ids")]
        paused_account_ids: Vec<String>,
        #[serde(default)]
        account_quota_floors: Option<serde_json::Map<String, Value>>,
    }
    let value: Config = serde_json::from_str(&f).map_err(|_| "服务状态解析失败")?;
    let ids: std::collections::HashSet<_> = value.account_ids.iter().collect();
    ok(
        ids.len() == value.account_ids.len()
            && value.account_ids.iter().all(|v| valid_id(v))
            && value.paused_account_ids.iter().all(|s| ids.contains(s)),
        "服务成员标识格式异常",
    )?;
    // Sort object keys at every depth for a stable digest. Array order is part
    // of the pool state. Runtime usage counters and timestamps are independent.
    let mut projection = serde_json::to_value(&value).map_err(|_| "服务快照编码失败")?;
    projection.sort_all_objects();
    let canonical = serde_json::to_vec(&projection).map_err(|_| "服务快照编码失败")?;
    Ok(PoolSnapshot {
        config_sha256: format!("{:x}", Sha256::digest(canonical)),
        enabled: value.enabled,
        routing_strategy: value.routing_strategy,
        gateway_mode: value.gateway_mode,
        account_ids: value.account_ids,
        paused_account_ids: value.paused_account_ids,
    })
}
fn verify_pool(p: &Plan) -> R<()> {
    if p.version == 2 {
        let expected = p.snapshot_pool.as_ref().ok_or("缺少服务快照")?;
        return ok(&pool_snapshot()? == expected, "服务快照已过期，请重新评估");
    }
    let f = read_checked(&root().join("codex_local_access.json"))?;
    #[derive(Deserialize)]
    #[serde(rename_all = "camelCase")]
    struct Pool {
        enabled: bool,
        routing_strategy: String,
        account_ids: Vec<String>,
        #[serde(default)]
        paused_account_ids: Vec<String>,
    }
    let q: Pool = serde_json::from_str(&f).map_err(|_| "服务状态解析失败")?;
    ok(
        q.enabled && q.routing_strategy == "auto" && q.paused_account_ids.is_empty(),
        "服务策略或暂停状态变化",
    )?;
    let ids: std::collections::HashSet<_> = q.account_ids.iter().collect();
    let expected: std::collections::HashSet<_> = p.rows.iter().map(|v| &v.account_id).collect();
    ok(
        ids == expected && ids.len() == p.rows.len() && ids.len() == q.account_ids.len(),
        "名册变化，先重算评估",
    )
}
fn selftest() -> R<()> {
    let parent = std::env::temp_dir()
        .canonicalize()
        .map_err(|_| "临时目录异常")?;
    let dir = parent.join(format!("cockpit-tag-mock-{}", uuid::Uuid::new_v4()));
    fs::create_dir(&dir).map_err(|_| "模拟目录创建失败")?;
    fs::create_dir(dir.join("codex_accounts")).map_err(|_| "模拟文件夹创建失败")?;
    ROOT.set(dir.clone()).map_err(|_| "重复初始化")?;
    let result = synthetic_tests();
    ok(
        dir.canonicalize().map_err(|_| "模拟目录解析失败")?.parent() == Some(parent.as_path()),
        "临时目录边界异常",
    )?;
    fs::remove_dir_all(dir).map_err(|_| "清理模拟文件失败")?;
    result
}
fn synthetic_tests() -> R<()> {
    credential_tests()?;
    let id = "codex_12345678901234567890123456789012";
    let member = "codex_00000000000000000000000000000000";
    let v = json!({"id":id,"tags":["保留批次","正常使用"],"last_switched_at":1797328319_i64,"opaque":{"nested":[1,2.08,false,null,"模拟字段"]},"quota":{"hourly":67},"note":"与标签无关","reauth_reason":"private_fixture","quota_error":{"code":"private_fixture"}});
    let encoded = store::serialize_account_file("codex", &v).map_err(|_| "模拟加密失败")?;
    fs::write(detail(id), encoded).map_err(|_| "写入模拟数据失败")?;
    let before = tags(&v)?;
    let after = next_tags(1, &before, "暂缓使用")?;
    invoke(id, &v, &after, None, None)?;
    let mut want = v.clone();
    want["tags"] = json!(["保留批次", "暂缓使用"]);
    ok(read_item(id)? == want, "非标签字段出现改变")?;
    ok(next_tags(1, &after, "暂缓使用")? == after, "幂等性异常")?;
    ok(
        invoke(id, &v, &after, None, None).is_err() && read_item(id)? == want,
        "未拒绝陈旧计划",
    )?;
    ok(
        next_tags(1, &vec!["其他".into(); 10], "正常使用").is_err()
            && next_tags(1, &before, "未知").is_err(),
        "标签边界异常",
    )?;
    ok(!valid_id("../其他"), "路径边界异常")?;
    invoke(id, &want, &before, None, None)?;
    ok(read_item(id)? == v, "模拟恢复不一致")?;
    let meta = read_meta(&json!([id]).to_string())?;
    ok(
        meta["rows"][0]
            == json!({"id":id,"tags":before,"created_at":null,"last_used":null,
        "requires_reauth":false,"has_reauth_reason":true,"quota_error_code":"other","floor_eligible":true,
        "token_generation":0,"token_updated_at":null,"reauth_clear_candidate":false,"reauth_recovered":false,
        "reauth_recovery_status":"insufficient_evidence","usage_updated_at":null,"quota_refresh_ok":false}),
        "只读字段投影异常",
    )?;
    ok(
        floor_eligible(&json!({"auth_mode":"oauth","token_source_mode":"managed"})),
        "正常 OAuth 资格校验失败",
    )?;
    for excluded in [
        json!({"auth_mode":"apikey"}),
        json!({"auth_mode":"unknown"}),
        json!({"auth_mode":null}),
        json!({"agent_identity":{}}),
        json!({"token_source_mode":" chatgpt_web_session "}),
        json!({"token_source_mode":false}),
        json!({"official_registration_id":"fixture"}),
    ] {
        ok(!floor_eligible(&excluded), "不合资格类型未被排除")?;
    }
    ok(
        read_meta(&json!([id, id]).to_string()).is_err(),
        "未拒绝重复账号",
    )?;
    let config = json!({"accountIds":[member],"pausedAccountIds":[member],"gatewayMode":"native","routingStrategy":"auto",
        "enabled":true,"accountQuotaFloors":{(member):{"hourlyPercent":5,"weeklyPercent":2}},"updatedAt":10});
    let config_path = root().join("codex_local_access.json");
    fs::write(&config_path, config.to_string()).map_err(|_| "模拟服务创建失败")?;
    let pool = pool_snapshot()?;
    let row = json!({"row":1,"accountId":id,"label":REAUTH,"before":before,"after":next_tags(2,&before,REAUTH)?});
    let input = json!({"version":2,"snapshotPool":pool,"rows":[row]});
    let decode = |value: Value| -> R<Plan> {
        serde_json::from_value(value).map_err(|_| "模拟计划解析错误".into())
    };
    let plan = decode(input.clone())?;
    ok(
        execute(&plan, false, 1).is_err()
            && execute(&plan, true, 1).is_err()
            && read_item(id)? == v,
        "拒绝误判授权失败",
    )?;
    let mut authenticated = v.clone();
    authenticated["requires_reauth"] = true.into();
    let encoded =
        store::serialize_account_file("codex", &authenticated).map_err(|_| "模拟加密失败")?;
    fs::write(detail(id), encoded).map_err(|_| "模拟写入失败")?;
    let mut refreshed = config.clone();
    refreshed["updatedAt"] = 11.into();
    refreshed["apiKeys"] = json!([{"lastUsedAt":11}]);
    fs::write(&config_path, refreshed.to_string()).map_err(|_| "模拟后台刷新失败")?;
    execute(&plan, false, 1)?;
    execute(&plan, true, 1)?;
    execute(&plan, true, 1)?;
    let mut expected = authenticated;
    expected["tags"] = row["after"].clone();
    ok(
        read_item(id)? == expected && metadata(id)?["requires_reauth"] == true,
        "真实授权标记与其余字段核验失败",
    )?;
    let mut duplicate = input;
    duplicate["rows"] = json!([row, row]);
    ok(
        execute(&decode(duplicate)?, true, 1).is_err(),
        "未拒绝重复计划",
    )?;
    for (field, replacement) in [
        ("accountIds", json!([member, id])),
        ("pausedAccountIds", json!([])),
        ("enabled", json!(false)),
        ("gatewayMode", json!("other")),
        ("routingStrategy", json!("other")),
        (
            "accountQuotaFloors",
            json!({(member):{"hourlyPercent":6,"weeklyPercent":2}}),
        ),
    ] {
        let mut modified = config.clone();
        modified[field] = replacement;
        fs::write(&config_path, modified.to_string()).map_err(|_| "模拟变更失败")?;
        ok(
            execute(&plan, true, 1).is_err(),
            "服务成员、路由或额度下限变化未被捕获",
        )?;
    }
    let labels = [
        "正常使用",
        "观察使用",
        "待评估",
        "优先复测",
        "暂缓使用",
        REAUTH,
    ]
    .map(String::from);
    for label in &labels {
        ok(
            next_tags(2, &labels, label)? == vec![label.clone()],
            "管理标签未互斥",
        )?;
    }
    ok(
        next_tags(1, &["待评估".into()], "正常使用")? == ["待评估", "正常使用"],
        "旧计划兼容性异常",
    )?;
    recovery_tests(id, &config, &config_path)?;
    expected["official_registration_id"] = "fixture".into();
    fs::write(
        detail(id),
        store::serialize_account_file("codex", &expected).map_err(|_| "模拟加密失败")?,
    )
    .map_err(|_| "模拟写入失败")?;
    ok(read_item(id).is_err(), "只读官方账号校验失败")?;
    println!("合成自测通过。");
    Ok(())
}
fn credential_tests() -> R<()> {
    let id = "codex_ffffffffffffffffffffffffffffffff";
    let input = json!([{"id":id,"email":"fixture@example.invalid","tags":["合成分组"]}]);
    let rows = export_requests(&input.to_string())?;
    let r = &rows[0];
    let mut account = json!({"id":id,"email":"FIXTURE@example.invalid","tags":["合成分组"],
        "auth_mode":"oauth","account_password":"SYNTHETIC-PASSWORD","two_factor_secret":"SYNTHETIC-2FA",
        "tokens":{"access_token":"SYNTHETIC-NOT-EXPORTED"},"note":"SYNTHETIC-NOTE"});
    fs::write(
        detail(id),
        store::serialize_account_file("codex", &account).map_err(|_| "模拟资料编码失败")?,
    )
    .map_err(|_| "模拟资料写入失败")?;
    let before = fs::read(detail(id)).map_err(|_| "模拟资料读取失败")?;
    let expected = json!({"id":id,"email":r.email,"account_password":"SYNTHETIC-PASSWORD",
        "two_factor_secret":"SYNTHETIC-2FA"});
    ok(
        export_credentials(&rows)? == json!({"rows":[expected]})
            && fs::read(detail(id)).map_err(|_| "模拟资料回读失败")? == before,
        "资料投影或只读保证异常",
    )?;
    let regular = metadata(id)?.to_string();
    ok(!regular.contains("SYNTHETIC"), "普通元数据包含资料字段")?;
    for (field, value) in [
        ("id", json!("other")),
        ("email", json!("other@example.invalid")),
        ("tags", json!([])),
        ("auth_mode", json!("apikey")),
        ("openai_api_key", json!("SYNTHETIC-KEY")),
        ("account_password", json!(123)),
        ("two_factor_secret", json!({})),
        ("password", json!("conflict")),
        ("twoFactorSecret", json!("conflict")),
    ] {
        let mut invalid = account.clone();
        invalid[field] = value;
        ok(
            credential_projection(r, &invalid).is_err(),
            "未拒绝无效资料或成员变动",
        )?;
    }
    for (canonical, aliases) in [
        ("account_password", vec!["accountPassword", "password"]),
        (
            "two_factor_secret",
            vec!["twoFactorSecret", "accountTwoFactorSecret"],
        ),
    ] {
        for alias in aliases {
            let mut changed = account.clone();
            let value = changed.as_object_mut().unwrap().remove(canonical).unwrap();
            changed[alias] = value;
            ok(
                credential_projection(r, &changed)? == expected,
                "资料别名不兼容",
            )?;
        }
    }
    account.as_object_mut().unwrap().remove("account_password");
    account["two_factor_secret"] = Value::Null;
    let empty = credential_projection(r, &account)?;
    ok(
        empty["account_password"].is_null() && empty["two_factor_secret"].is_null(),
        "缺失字段未保留为空",
    )?;
    ok(
        export_requests("[]").is_err()
            && export_requests(&json!([input[0], input[0]]).to_string()).is_err()
            && export_requests(&json!([{"id":"../bad","email":r.email,"tags":[]}]).to_string())
                .is_err(),
        "资料请求边界异常",
    )?;
    Ok(())
}
fn recovery_tests(id: &str, config: &Value, config_path: &Path) -> R<()> {
    let mut empty = config.clone();
    empty["pausedAccountIds"] = Value::Null;
    fs::write(config_path, empty.to_string()).map_err(|_| "模拟配置失败")?;
    let pool = pool_snapshot()?;
    empty["pausedAccountIds"] = json!([]);
    fs::write(config_path, empty.to_string()).map_err(|_| "模拟配置失败")?;
    ok(
        pool == pool_snapshot()? && pool.paused_account_ids.is_empty(),
        "暂停字段空值不等价",
    )?;
    let encode = |path: &Path, v: &Value| -> R<()> {
        let data = store::serialize_account_file("codex", v).map_err(|_| "模拟加密失败")?;
        fs::write(path, data).map_err(|_| "模拟账号保存失败".into())
    };
    let before = json!(["自定义", REAUTH, "观察使用", REIMPORT, "批次"]);
    let after = json!(["自定义", "观察使用", REIMPORT, "批次"]);
    let row = json!({"row":1,"accountId":id,"label":REAUTH,"before":before,"after":after});
    let plan_for = |row: Value| -> R<Plan> {
        serde_json::from_value(json!({"version":2,"snapshotPool":pool,"rows":[row]}))
            .map_err(|_| "模拟清理计划失败".into())
    };
    let path = detail(id);
    let backup = modules::backup(&path)?;
    let failed = json!({"id":id,"tags":before,"auth_mode":"oauth","token_source_mode":"managed","requires_reauth":true,
        "reauth_reason":"fixture_failure","token_generation":2,"token_updated_at":100,"tokens":{"access_token":"fixture"}});
    let mut restored = failed.clone();
    let current = restored.as_object_mut().ok_or("模拟账号格式错误")?;
    current.remove("requires_reauth");
    current.remove("reauth_reason");
    current.insert("token_generation".into(), json!(3));
    current.insert("token_updated_at".into(), json!(200));
    encode(&backup, &failed)?;
    encode(&path, &failed)?;
    let plan = plan_for(row.clone())?;
    let mut legacy_failure = failed.clone();
    legacy_failure
        .as_object_mut()
        .unwrap()
        .remove("token_generation");
    encode(&backup, &legacy_failure)?;
    ok(
        prior_failed_generation(id) == Some(0),
        "历史失效账号缺省代数错误",
    )?;
    legacy_failure["token_generation"] = Value::Null;
    encode(&backup, &legacy_failure)?;
    ok(
        prior_failed_generation(id).is_none(),
        "无效代数误作历史缺省值",
    )?;
    encode(&backup, &failed)?;
    ok(
        execute_plan(&plan, true, 1, true).is_err()
            && metadata(id)?["reauth_recovery_status"] == "still_required",
        "仍需授权时清理被放行",
    )?;
    for (field, value) in [
        ("token_source_mode", json!("chatgpt_web_session")),
        ("authorizationStatus", json!("pending")),
        ("reauth_reason", json!("failure")),
        ("token_generation", json!(2)),
        ("tokens", json!({"access_token":" "})),
        ("token_updated_at", Value::Null),
        ("requires_reauth", Value::Null),
    ] {
        let mut insufficient = restored.clone();
        insufficient[field] = value;
        insufficient["quota"] = json!({"remaining":100});
        encode(&path, &insufficient)?;
        ok(
            execute_plan(&plan, true, 1, true).is_err() && read_item(id)? == insufficient,
            "恢复条件不足仍变更",
        )?;
    }
    encode(&path, &restored)?;
    encode(&backup, &restored)?;
    ok(
        metadata(id)?["reauth_clear_candidate"] == true
            && metadata(id)?["reauth_recovered"] == false
            && execute_plan(&plan, true, 1, true).is_err(),
        "未证明失效代数已经推进",
    )?;
    encode(&backup, &failed)?;
    ok(
        metadata(id)?["reauth_recovery_status"] == "backup_generation_advanced",
        "遗漏备份恢复证据",
    )?;
    execute_plan(&plan, false, 1, true)?;
    execute_plan(&plan, true, 1, true)?;
    let mut expected = restored.clone();
    expected["tags"] = after.clone();
    ok(
        read_item(id)? == expected,
        "备份判据清理未保留其他字段或标签",
    )?;
    execute_plan(&plan, true, 1, true)?;
    let mut seen = row.clone();
    seen["failedGeneration"] = json!(2);
    seen["evidenceSource"] = json!("observed_generation");
    let seen_plan = plan_for(seen.clone())?;
    encode(&path, &restored)?;
    encode(&backup, &restored)?;
    execute_plan(&seen_plan, false, 1, true)?;
    let mut latest_failure = failed.clone();
    latest_failure["token_generation"] = json!(3);
    encode(&backup, &latest_failure)?;
    ok(
        execute_plan(&seen_plan, true, 1, true).is_err(),
        "旧观测忽略了较新的失效代数",
    )?;
    encode(&backup, &restored)?;
    let planned_tags = tags(&expected)?;
    ok(
        invoke(
            id,
            &restored,
            &planned_tags,
            Some(AuthCheck::Recovery(Some(3))),
            Some(&pool),
        )
        .is_err()
            && read_item(id)? == restored,
        "写锁未拒绝无效代数",
    )?;
    let mut concurrent = restored.clone();
    concurrent["unrelated"] = json!("concurrent");
    encode(&path, &concurrent)?;
    ok(
        invoke(
            id,
            &restored,
            &planned_tags,
            Some(AuthCheck::Recovery(Some(2))),
            Some(&pool),
        )
        .is_err()
            && read_item(id)? == concurrent,
        "并发字段变化未被拒绝",
    )?;
    let mut stale = restored.clone();
    stale["tags"] = json!([REAUTH, "外部新增"]);
    encode(&path, &stale)?;
    ok(
        execute_plan(&seen_plan, true, 1, true).is_err() && read_item(id)? == stale,
        "陈旧标签未被拒绝",
    )?;
    encode(&path, &restored)?;
    for (field, value) in [
        ("after", json!(["自定义"])),
        ("label", json!("正常使用")),
        ("failedGeneration", json!(3)),
        ("evidenceSource", json!("encrypted_backup")),
    ] {
        let mut wrong = seen.clone();
        wrong[field] = value;
        ok(
            execute_plan(&plan_for(wrong)?, true, 1, true).is_err() && read_item(id)? == restored,
            "错误清理计划被放行",
        )?;
    }
    execute_plan(&seen_plan, true, 1, true)?;
    let mut second = seen;
    second["label"] = json!(REIMPORT);
    second["before"] = after;
    second["after"] = json!(["自定义", "观察使用", "批次"]);
    execute_plan(&plan_for(second.clone())?, true, 1, true)?;
    expected["tags"] = second["after"].clone();
    ok(read_item(id)? == expected, "第二种授权标签清理失败")?;
    let at = chrono::Utc::now().timestamp() as u64;
    let mut online = restored.clone();
    online["usage_updated_at"] = json!(at);
    online["quota"] = json!({"hourly_percentage":100});
    online["quota_error"] = Value::Null;
    let mut fresh = row.clone();
    fresh["verifiedQuotaAt"] = json!(at);
    fresh["verifiedGeneration"] = json!(3);
    fresh["evidenceSource"] = json!("refreshed_quota");
    for (field, value) in [
        ("usage_updated_at", json!(at - 121)),
        ("usage_updated_at", json!(at + 60)),
        ("requires_reauth", json!(true)),
        ("quota_error", json!({"code":"invalid_token"})),
        ("quota", Value::Null),
        ("token_generation", json!(4)),
    ] {
        let mut invalid = online.clone();
        invalid[field] = value;
        encode(&path, &invalid)?;
        ok(
            execute_plan(&plan_for(fresh.clone())?, true, 1, true).is_err()
                && read_item(id)? == invalid,
            "未拒绝无效实时额度证据",
        )?;
    }
    encode(&path, &online)?;
    let mut mixed = fresh.clone();
    mixed["failedGeneration"] = json!(2);
    ok(
        execute_plan(&plan_for(mixed)?, true, 1, true).is_err(),
        "混合证据未被拒绝",
    )?;
    execute_plan(&plan_for(fresh.clone())?, false, 1, true)?;
    execute_plan(&plan_for(fresh)?, true, 1, true)?;
    online["tags"] = row["after"].clone();
    ok(read_item(id)? == online, "实时额度清理改变了其他字段")
}
fn run() -> R<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args == ["capabilities"] {
        println!(
            "{}",
            json!({"version":env!("CARGO_PKG_VERSION"),"protocol":1,
                             "features":["credential_export","metadata"]})
        );
        return Ok(());
    }
    if args == ["--license"] {
        print!("{}", include_str!("../NOTICE.md"));
        return Ok(());
    }
    let write = args
        .first()
        .is_some_and(|cmd| matches!(cmd.as_str(), "apply" | "clear-reauth"));
    if write {
        ok(
            std::env::var("COCKPIT_REVIEW_ALLOW_WRITE").as_deref() == Ok("1"),
            "只读模式，已拒绝原生标签写入",
        )?;
    }
    if args == ["selftest"] {
        return selftest();
    }
    if args.first().is_some_and(|cmd| cmd == "export-credentials") {
        ok(
            args == ["export-credentials", "--confirm-sensitive-export"],
            "请明确确认导出登录资料",
        )?;
        let mut content = String::new();
        std::io::stdin()
            .take(4 * 1024 * 1024 + 1)
            .read_to_string(&mut content)
            .map_err(|_| "资料导出输入读取失败")?;
        ok(content.len() <= 4 * 1024 * 1024, "资料导出请求超限")?;
        let requests = export_requests(&content)?;
        init_local()?;
        let result = export_credentials(&requests)?;
        println!("{}", result);
        return Ok(());
    }
    if args == ["read-pool"] {
        init_local()?;
        println!("{}", json!(pool_snapshot()?));
        return Ok(());
    }
    if args.len() == 2 && args[0] == "read-meta" {
        let content = read_checked(Path::new(&args[1]))?;
        init_local()?;
        println!("{}", read_meta(&content)?);
        return Ok(());
    }
    ok(
        args.len() == 4
            && ["verify", "apply", "verify-reauth", "clear-reauth"].contains(&args[0].as_str()),
        "计划命令需要清单、摘要和本次最多变更数",
    )?;
    let content = read_checked(Path::new(&args[1]))?;
    let hash = format!("{:x}", Sha256::digest(content.as_bytes()));
    ok(hash.eq_ignore_ascii_case(&args[2]), "计划校验值不符")?;
    let plan: Plan = serde_json::from_str(&content).map_err(|_| "清单格式异常")?;
    let max = args[3].parse::<usize>().map_err(|_| "数量格式错误")?;
    init_local()?;
    execute_plan(
        &plan,
        write,
        max,
        matches!(args[0].as_str(), "verify-reauth" | "clear-reauth"),
    )
}
fn check_row(version: u32, r: &Row, recovery: bool) -> R<()> {
    if !recovery {
        return ok(
            next_tags(version, &r.before, &r.label)? == r.after,
            "预期管理标签不匹配",
        );
    }
    ok(
        matches!(r.label.as_str(), REAUTH | REIMPORT) && r.before.contains(&r.label),
        "不是可清理的授权标签",
    )?;
    ok(
        r.before
            .iter()
            .filter(|tag| *tag != &r.label)
            .eq(r.after.iter()),
        "清理计划改变了其他标签",
    )?;
    ok(
        r.verified_quota_at.is_none() || r.failed_generation.is_none(),
        "不能混用两类恢复证据",
    )?;
    ok(
        r.verified_quota_at.is_some() == r.verified_generation.is_some(),
        "实时查询缺少凭证代数绑定",
    )?;
    let source = if r.verified_quota_at.is_some() {
        "refreshed_quota"
    } else if r.failed_generation.is_some() {
        "observed_generation"
    } else {
        "encrypted_backup"
    };
    ok(
        r.evidence_source.as_deref().is_none_or(|s| s == source),
        "失效基线与证据来源不符",
    )
}
fn row_auth(version: u32, r: &Row, recovery: bool) -> Option<AuthCheck> {
    if recovery {
        Some(match r.verified_quota_at {
            Some(at) => AuthCheck::FreshQuota(at, r.verified_generation.unwrap_or(0)),
            None => AuthCheck::Recovery(r.failed_generation),
        })
    } else if version == 2 {
        Some(AuthCheck::Managed(r.label == REAUTH))
    } else {
        None
    }
}
fn execute(plan: &Plan, apply: bool, max: usize) -> R<()> {
    execute_plan(plan, apply, max, false)
}
fn execute_plan(plan: &Plan, apply: bool, max: usize, recovery: bool) -> R<()> {
    ok(
        matches!(plan.version, 1 | 2) && !plan.rows.is_empty() && max <= plan.rows.len(),
        "清单数量不符",
    )?;
    ok(!recovery || plan.version == 2, "授权清理需要 v2 服务快照")?;
    let ids: std::collections::HashSet<_> = plan.rows.iter().map(|v| &v.account_id).collect();
    ok(ids.len() == plan.rows.len(), "计划含重复账号")?;
    verify_pool(&plan)?;
    let mut done = 0;
    let mut pending = 0;
    let mut changed = 0;
    let mut pending_recoveries = std::collections::HashSet::new();
    for (i, r) in plan.rows.iter().enumerate() {
        ok(
            r.row == i + 1 && valid_id(&r.account_id),
            "计划行号或账号标识不匹配",
        )?;
        check_row(plan.version, r, recovery)?;
        let a = read_item(&r.account_id).map_err(|e| format!("第 {} 行，{}", r.row, e))?;
        let now = tags(&a)?;
        // A successful clear replaces the encrypted backup. An exact after-state
        // is an idempotent no-op; require the evidence on every actual removal.
        if !recovery || now != r.after {
            if let Some(auth) = row_auth(plan.version, r, recovery) {
                auth.verify(&r.account_id, &a)?;
            }
        }
        if now == r.after {
            done += 1;
        } else {
            ok(now == r.before, "原标签已被他人修改，停止")?;
            if recovery {
                pending_recoveries.insert(&r.account_id);
            }
            pending += 1;
        }
    }
    println!(
        "名册 {}，已符合 {}，待补 {}。",
        plan.rows.len(),
        done,
        pending
    );
    if apply {
        for r in &plan.rows {
            if changed >= max {
                break;
            }
            verify_pool(&plan)?;
            let a = read_item(&r.account_id)?;
            let now = tags(&a)?;
            let auth = row_auth(plan.version, r, recovery);
            if !recovery || now != r.after {
                if let Some(gate) = auth {
                    gate.verify(&r.account_id, &a)?;
                }
            }
            if now == r.after {
                continue;
            }
            ok(now == r.before, "原标签已变更")?;
            ok(
                !recovery || pending_recoveries.contains(&r.account_id),
                "预检后重新出现授权标签，停止",
            )?;
            invoke(
                &r.account_id,
                &a,
                &r.after,
                auth,
                plan.snapshot_pool.as_ref(),
            )
            .map_err(|e| format!("第 {} 行，{}", r.row, e))?;
            let mut wanted = a;
            wanted["tags"] = json!(&r.after);
            ok(
                read_item(&r.account_id)? == wanted,
                "逐字段核验未通过，停止",
            )?;
            changed += 1;
            println!("第 {} 行，{}，已回读，其他字段未变。", r.row, r.label);
        }
        verify_pool(&plan)?;
    }
    println!("此次变更 {changed}，未处理 {}。", pending - changed);
    Ok(())
}
fn main() {
    std::panic::set_hook(Box::new(|_| eprintln!("后台异常，未输出原数据。")));
    if let Err(msg) = run() {
        if std::env::args().nth(1).as_deref() == Some("export-credentials") {
            // Export errors are an enum-like protocol. No account text, raw
            // source error or arbitrary field is included in this response.
            let code = match msg.as_str() {
                "账号邮箱或标签已变化" | "账号版本不一致" | "身份不符或只读成员" => {
                    "selection_stale"
                }
                "资料导出不支持此账号类型" => "unsupported_account",
                "资料字段类型异常"
                | "资料字段别名冲突"
                | "账号邮箱格式异常"
                | "账号邮箱含控制字符"
                | "既有标签格式异常"
                | "资料导出请求格式异常"
                | "资料导出账号标识或数量异常" => "credential_invalid",
                _ => "adapter_unavailable",
            };
            eprintln!("{}", json!({"code":code}));
        } else {
            eprintln!("{}", msg);
        }
        std::process::exit(1)
    }
}
