use super::{check_source_file, ProbeCleanup, ProbeReport};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};

#[derive(Deserialize, Serialize)]
struct DisabledSources {
    version: u32,
    directory: PathBuf,
    disabled: BTreeMap<String, String>,
}

#[derive(Serialize)]
pub(super) struct SourceFailure {
    pub(super) name: String,
    pub(super) reason: String,
}

#[derive(Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct SourceDisableResult {
    pub(super) disabled: Vec<String>,
    pub(super) already_disabled: Vec<String>,
    pub(super) failed: Vec<SourceFailure>,
}

#[derive(Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct SourceRestoreResult {
    pub(super) restored: Vec<String>,
    pub(super) already_enabled: Vec<String>,
    pub(super) failed: Vec<SourceFailure>,
}

fn same_directory(saved: &Path, current: &Path) -> bool {
    if !saved.is_absolute() {
        return false;
    }
    #[cfg(windows)]
    {
        let normalize = |path: &Path| {
            std::path::absolute(path).map(|dir| PathBuf::from(dir.to_string_lossy().to_lowercase()))
        };
        matches!((normalize(saved), normalize(current)), (Ok(left), Ok(right)) if left == right)
    }
    #[cfg(not(windows))]
    {
        saved == current
    }
}

fn is_link(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        meta.file_attributes() & 0x400 != 0
    }
    #[cfg(not(windows))]
    {
        meta.is_symlink()
    }
}

fn state_metadata(path: &Path) -> Result<Option<fs::Metadata>, String> {
    let parent = path.parent().ok_or("停用名单路径无效")?;
    let metadata = |target: &Path| match fs::symlink_metadata(target) {
        Ok(meta) => Ok(Some(meta)),
        Err(err) if err.kind() == ErrorKind::NotFound => Ok(None),
        Err(err) => Err(format!("读取停用名单属性失败：{err}")),
    };
    let Some(directory) = metadata(parent)? else { return Ok(None) };
    if is_link(&directory) || !directory.is_dir() {
        return Err("停用名单的存放位置不是普通目录".into());
    }
    let file = metadata(path)?;
    if file.as_ref().is_some_and(|meta| is_link(meta) || !meta.is_file()) {
        return Err("停用名单不是普通文件".into());
    }
    Ok(file)
}

impl DisabledSources {
    fn load(dir: &Path, path: &Path) -> Result<Self, String> {
        let directory = std::path::absolute(dir).map_err(|err| format!("获取音源目录失败：{err}"))?;
        if state_metadata(path)?.is_none() {
            return Ok(Self { version: 1, directory, disabled: BTreeMap::new() });
        }
        let data = fs::read(path).map_err(|err| format!("读取停用名单失败：{err}"))?;
        let saved: Self = serde_json::from_slice(&data).map_err(|err| format!("停用名单损坏：{err}"))?;
        if saved.version != 1 || !same_directory(&saved.directory, &directory) {
            return Err("停用名单版本或绑定的音源目录不匹配".into());
        }
        if saved.disabled.iter().any(|(name, hash)| {
            check_source_file(name).is_err() || hash.len() != 64
                || !hash.bytes().all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        }) {
            return Err("停用名单包含无效文件名或内容哈希".into());
        }
        Ok(saved)
    }

    fn save(&self, path: &Path) -> Result<(), String> {
        if state_metadata(path)?.is_some_and(|meta| meta.permissions().readonly()) {
            return Err("停用名单只读".into());
        }
        let parent = path.parent().ok_or("停用名单路径无效")?;
        let data = serde_json::to_vec_pretty(self).map_err(|err| format!("生成停用名单失败：{err}"))?;
        let write = || -> std::io::Result<()> {
            fs::create_dir_all(parent)?;
            let mut temp = tempfile::NamedTempFile::new_in(parent)?;
            temp.write_all(&data)?;
            temp.as_file().sync_all()?;
            temp.into_temp_path().persist(path).map_err(|err| err.error)
        };
        write().map_err(|err| format!("保存停用名单失败：{err}"))
    }

    fn commit(&self, path: &Path, changed: &mut Vec<String>, failed: &mut Vec<SourceFailure>) {
        if changed.is_empty() {
            return;
        }
        if let Err(reason) = self.save(path) {
            failed.extend(changed.drain(..).map(|name| SourceFailure { name, reason: reason.clone() }));
        }
    }

    fn matching_files(&self, dir: &Path) -> Result<Vec<String>, String> {
        let mut matched = Vec::new();
        for (name, expected) in &self.disabled {
            if source_hash(dir, name)?.as_ref() == Some(expected) {
                matched.push(name.clone());
            }
        }
        Ok(matched)
    }
}

fn source_hash(dir: &Path, name: &str) -> Result<Option<String>, String> {
    let file = dir.join(name);
    let meta = match fs::symlink_metadata(&file) {
        Ok(meta) => meta,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(format!("读取音源文件属性失败：{err}")),
    };
    if is_link(&meta) || !meta.is_file() {
        return Err("不是普通音源文件".into());
    }
    let data = fs::read(file).map_err(|err| format!("无法读取文件：{err}"))?;
    Ok(Some(format!("{:x}", Sha256::digest(data))))
}

fn verify_probed_source(
    dir: &Path,
    name: &str,
    disabled: &BTreeMap<String, String>,
    allowed: &HashMap<String, String>,
) -> Result<Option<String>, String> {
    check_source_file(name)?;
    if !disabled.contains_key(name) && !allowed.contains_key(name) {
        return Err("未确认文件内全部音源失活，请重新体检".into());
    }
    let hash = source_hash(dir, name)?.ok_or("音源文件不存在，请重新体检")?;
    if disabled.get(name) == Some(&hash) {
        return Ok(None);
    }
    if allowed.get(name) != Some(&hash) {
        return Err("文件已变更，请重新体检".into());
    }
    Ok(Some(hash))
}

impl ProbeCleanup {
    pub(super) fn disabled_names(&self, dir: &Path, path: &Path) -> Result<Vec<String>, String> {
        let _guard = self.0.lock().unwrap_or_else(|err| err.into_inner());
        DisabledSources::load(dir, path)?.matching_files(dir)
    }

    pub(super) fn disable(&self, dir: &Path, path: &Path, names: Vec<String>) -> Result<SourceDisableResult, String> {
        let mut guard = self.0.lock().unwrap_or_else(|err| err.into_inner());
        let mut state = DisabledSources::load(dir, path)?;
        let allowed = guard.get_or_insert_with(HashMap::new);
        let mut result = SourceDisableResult::default();
        let mut seen = HashSet::new();
        for name in names.into_iter().filter(|name| seen.insert(name.clone())) {
            match verify_probed_source(dir, &name, &state.disabled, allowed) {
                Ok(Some(hash)) => {
                    state.disabled.insert(name.clone(), hash);
                    result.disabled.push(name);
                }
                Ok(None) => result.already_disabled.push(name),
                Err(reason) => result.failed.push(SourceFailure { name, reason }),
            }
        }
        state.commit(path, &mut result.disabled, &mut result.failed);
        for name in result.disabled.iter().chain(&result.already_disabled) {
            allowed.remove(name);
        }
        Ok(result)
    }

    pub(super) fn restore(&self, dir: &Path, path: &Path, names: Vec<String>) -> Result<SourceRestoreResult, String> {
        let mut guard = self.0.lock().unwrap_or_else(|err| err.into_inner());
        let mut state = DisabledSources::load(dir, path)?;
        let mut result = SourceRestoreResult::default();
        let mut seen = HashSet::new();
        for name in names.into_iter().filter(|name| seen.insert(name.clone())) {
            if let Err(reason) = check_source_file(&name) {
                result.failed.push(SourceFailure { name, reason });
            } else if state.disabled.remove(&name).is_some() {
                result.restored.push(name);
            } else {
                result.already_enabled.push(name);
            }
        }
        state.commit(path, &mut result.restored, &mut result.failed);
        if !result.restored.is_empty() {
            let allowed = guard.get_or_insert_with(HashMap::new);
            for name in &result.restored {
                allowed.remove(name);
            }
        }
        Ok(result)
    }

    pub(super) fn filter_report(&self, dir: &Path, path: &Path, report: &mut ProbeReport, cached: bool) -> Result<(), String> {
        let mut guard = self.0.lock().unwrap_or_else(|err| err.into_inner());
        let state = DisabledSources::load(dir, path)?;
        let disabled: HashSet<_> = state.matching_files(dir)?.into_iter().collect();
        report.sources.retain(|row| !disabled.contains(&row.file_name));
        let allowed = report.prepare_cleanup();
        if cached {
            let current = guard.get_or_insert_with(|| allowed.clone());
            report.dead_files.retain(|name| current.get(name) == allowed.get(name));
        } else {
            *guard = Some(allowed);
        }
        Ok(())
    }
}
