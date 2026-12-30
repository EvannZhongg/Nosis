use super::*;
use std::{
    ffi::OsStr,
    os::windows::{
        ffi::OsStrExt,
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
    },
    ptr::{null, null_mut},
};
use windows_sys::Win32::{
    Foundation::{
        CloseHandle, DUPLICATE_SAME_ACCESS, DuplicateHandle, FILETIME, GetLastError, HANDLE, LUID,
        LocalFree, SetLastError, WAIT_ABANDONED, WAIT_OBJECT_0, WAIT_TIMEOUT,
    },
    Security::Authorization::{
        ConvertStringSidToSidW, EXPLICIT_ACCESS_W, GRANT_ACCESS, GetNamedSecurityInfoW,
        REVOKE_ACCESS, SE_FILE_OBJECT, SetEntriesInAclW, SetNamedSecurityInfoW, TRUSTEE_IS_SID,
        TRUSTEE_IS_UNKNOWN, TRUSTEE_W,
    },
    Security::{
        AdjustTokenPrivileges, CreateRestrictedToken, CreateWellKnownSid,
        DACL_SECURITY_INFORMATION, DISABLE_MAX_PRIVILEGE, GetTokenInformation, LUA_TOKEN,
        LUID_AND_ATTRIBUTES, LookupPrivilegeValueW, SE_PRIVILEGE_ENABLED, SID_AND_ATTRIBUTES,
        SUB_CONTAINERS_AND_OBJECTS_INHERIT, SetTokenInformation, TOKEN_ADJUST_DEFAULT,
        TOKEN_ADJUST_PRIVILEGES, TOKEN_ASSIGN_PRIMARY, TOKEN_DUPLICATE, TOKEN_PRIVILEGES,
        TOKEN_QUERY, TOKEN_USER, TokenDefaultDacl, TokenGroups, TokenUser, WRITE_RESTRICTED,
        WinWorldSid,
    },
    Storage::FileSystem::{
        CreateFileW, FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS, FILE_GENERIC_WRITE,
        FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE, GetFileAttributesW,
        INVALID_FILE_ATTRIBUTES, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH, MoveFileExW,
        OPEN_EXISTING, WRITE_DAC,
    },
    System::{
        JobObjects::{
            AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation,
            SetInformationJobObject, TerminateJobObject,
        },
        Threading::{
            CREATE_NEW_PROCESS_GROUP, CREATE_SUSPENDED, CREATE_UNICODE_ENVIRONMENT, CreateMutexW,
            CreateProcessAsUserW, CreateProcessW, DeleteProcThreadAttributeList,
            EXTENDED_STARTUPINFO_PRESENT, GetCurrentProcess, GetCurrentProcessId,
            GetExitCodeProcess, GetProcessTimes, INFINITE, InitializeProcThreadAttributeList,
            OpenProcess, OpenProcessToken, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, PROCESS_INFORMATION,
            PROCESS_QUERY_LIMITED_INFORMATION, ReleaseMutex, ResumeThread, STARTF_USESTDHANDLES,
            STARTUPINFOEXW, TerminateProcess, UpdateProcThreadAttribute, WaitForSingleObject,
        },
    },
};

const FILE_GENERIC_READ: u32 = 0x00120089;
const FILE_GENERIC_EXECUTE: u32 = 0x001200A0;
const DELETE: u32 = 0x00010000;
const FILE_DELETE_CHILD: u32 = 0x40;
const STANDARD_RIGHTS_WRITE: u32 = 0x00020000;
const WORKSPACE_GRANT: u32 =
    (FILE_GENERIC_READ | FILE_GENERIC_WRITE | FILE_GENERIC_EXECUTE | DELETE | FILE_DELETE_CHILD)
        & !STANDARD_RIGHTS_WRITE;
const GENERIC_ALL: u32 = 0x10000000;
const SE_GROUP_LOGON_ID: u32 = 0xC0000000;
const SYNCHRONIZE: u32 = 0x00100000;

pub(super) fn execute(
    program: &str,
    args: &[String],
    cwd: &Path,
    environment: &HashMap<String, String>,
    stdin: Option<Vec<u8>>,
    timeout: u64,
    locale_encoding: &str,
    spool: &Path,
    events: Sender<ProcessEvent>,
    receiver: &Receiver<ProcessEvent>,
    policy: WindowsPolicy,
) -> Result<(i32, String, String, bool, Option<Spool>, Option<Spool>), Box<dyn std::error::Error>> {
    let sandbox = Sandbox::new(&policy)?;
    let result = sandbox.run(
        program,
        args,
        cwd,
        environment,
        stdin,
        timeout,
        locale_encoding,
        spool,
        events,
        receiver,
    );
    let cleanup = sandbox.close();
    match (result, cleanup) {
        (Ok(v), Ok(())) => Ok(v),
        (Err(e), _) => Err(e),
        (Ok(_), Err(e)) => Err(Box::new(e)),
    }
}

struct Sandbox {
    token: OwnedHandle,
    leases: Vec<Lease>,
}

pub(super) struct HostChild {
    pub(super) stdin: io::PipeWriter,
    pub(super) stdout: io::PipeReader,
    pub(super) stderr: io::PipeReader,
    pub(super) process: OwnedHandle,
    pub(super) job: OwnedHandle,
}

pub(super) fn spawn_host(
    program: &str,
    args: &[String],
    cwd: &Path,
    env: &HashMap<String, String>,
) -> io::Result<HostChild> {
    let mut application = host_application(program, env)?;
    let command = if application
        .extension()
        .and_then(OsStr::to_str)
        .is_some_and(|ext| ext.eq_ignore_ascii_case("cmd") || ext.eq_ignore_ascii_case("bat"))
    {
        let command = batch_command_line(&application, args)?;
        let system_root = std::env::var_os("SystemRoot").ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::NotFound,
                "SystemRoot is required to locate cmd.exe",
            )
        })?;
        application = PathBuf::from(system_root).join(r"System32\cmd.exe");
        command
    } else {
        command_line(program, args)?
    };
    let (input, stdin) = io::pipe()?;
    let (stdout, output) = io::pipe()?;
    let (stderr, error) = io::pipe()?;
    let job = create_job(false)?;
    let process = spawn_process(
        Some(&application),
        command,
        cwd,
        env,
        [
            input.as_raw_handle(),
            output.as_raw_handle(),
            error.as_raw_handle(),
        ],
        None,
        &job,
    )?;
    Ok(HostChild {
        stdin,
        stdout,
        stderr,
        process,
        job,
    })
}

pub(super) fn wait_for_exit(process: OwnedHandle) -> io::Result<i32> {
    if unsafe { WaitForSingleObject(process.as_raw_handle(), INFINITE) } != WAIT_OBJECT_0 {
        return Err(last_error("WaitForSingleObject"));
    }
    let mut code = 1;
    if unsafe { GetExitCodeProcess(process.as_raw_handle(), &mut code) } == 0 {
        return Err(last_error("GetExitCodeProcess"));
    }
    Ok(code as i32)
}

pub(super) fn terminate_job(job: &OwnedHandle) {
    unsafe {
        TerminateJobObject(job.as_raw_handle(), 1);
    }
}

struct OwnedSid(*mut core::ffi::c_void);
impl Drop for OwnedSid {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                LocalFree(self.0);
            }
        }
    }
}

impl Sandbox {
    fn new(policy: &WindowsPolicy) -> Result<Self, Box<dyn std::error::Error>> {
        validate_workspace(&policy.workspace)?;
        cleanup_stale_leases()?;
        let current_token = open_current_token(
            TOKEN_QUERY
                | TOKEN_DUPLICATE
                | TOKEN_ASSIGN_PRIMARY
                | TOKEN_ADJUST_PRIVILEGES
                | TOKEN_ADJUST_DEFAULT,
        )?;
        let groups = token_info(current_token.as_raw_handle(), TokenGroups)?;
        let group_count = unsafe { *(groups.as_ptr() as *const u32) } as usize;
        let first = unsafe { groups.as_ptr().cast::<u8>().add(8) as *const SID_AND_ATTRIBUTES };
        let logon = (0..group_count)
            .find_map(|i| {
                let entry = unsafe { &*first.add(i) };
                (entry.Attributes & SE_GROUP_LOGON_ID as u32 == SE_GROUP_LOGON_ID as u32)
                    .then_some(entry.Sid)
            })
            .ok_or("the current access token has no logon SID")?;
        let mut world_buf = [0u8; 68];
        let mut world_size = world_buf.len() as u32;
        if unsafe {
            CreateWellKnownSid(
                WinWorldSid,
                null_mut(),
                world_buf.as_mut_ptr().cast(),
                &mut world_size,
            )
        } == 0
        {
            return Err(last_error("CreateWellKnownSid").into());
        }
        let mut leases = Vec::new();
        let ws_sid = acquire_lease(&policy.workspace, policy.lease.as_ref(), false, &mut leases)?;
        let tmp_sid = acquire_lease(
            &policy.private_tmp,
            None,
            policy.private_tmp_owner.is_some(),
            &mut leases,
        )?;
        let restrict = [
            SID_AND_ATTRIBUTES {
                Sid: logon,
                Attributes: 0,
            },
            SID_AND_ATTRIBUTES {
                Sid: world_buf.as_mut_ptr().cast(),
                Attributes: 0,
            },
            SID_AND_ATTRIBUTES {
                Sid: ws_sid.0,
                Attributes: 0,
            },
            SID_AND_ATTRIBUTES {
                Sid: tmp_sid.0,
                Attributes: 0,
            },
        ];
        let mut token: HANDLE = null_mut();
        if unsafe {
            CreateRestrictedToken(
                current_token.as_raw_handle(),
                DISABLE_MAX_PRIVILEGE | LUA_TOKEN | WRITE_RESTRICTED,
                0,
                null(),
                0,
                null(),
                restrict.len() as u32,
                restrict.as_ptr(),
                &mut token,
            )
        } == 0
        {
            return Err(last_error("CreateRestrictedToken").into());
        }
        let token = unsafe { OwnedHandle::from_raw_handle(token) };
        let user_info = token_info(current_token.as_raw_handle(), TokenUser)?;
        let user_sid = unsafe { (*(user_info.as_ptr() as *const TOKEN_USER)).User.Sid };
        set_default_dacl(
            token.as_raw_handle(),
            &[
                logon,
                world_buf.as_mut_ptr().cast(),
                ws_sid.0,
                tmp_sid.0,
                user_sid,
            ],
        )?;
        enable_privilege(token.as_raw_handle(), "SeChangeNotifyPrivilege")?;
        drop(current_token);
        drop(ws_sid);
        drop(tmp_sid);
        Ok(Self { token, leases })
    }

    fn run(
        &self,
        program: &str,
        args: &[String],
        cwd: &Path,
        env: &HashMap<String, String>,
        stdin: Option<Vec<u8>>,
        timeout: u64,
        locale_encoding: &str,
        spool: &Path,
        events: Sender<ProcessEvent>,
        receiver: &Receiver<ProcessEvent>,
    ) -> Result<(i32, String, String, bool, Option<Spool>, Option<Spool>), Box<dyn std::error::Error>>
    {
        if let Ok(ProcessEvent::Cancelled) = receiver.try_recv() {
            return Err("command cancelled".into());
        }
        let input_path = spool.join(format!("nosis-shell-{}-stdin", uuid::Uuid::new_v4()));
        if let Some(data) = stdin {
            fs::write(&input_path, data)?;
        }
        let input = File::open(&input_path).or_else(|_| File::open("NUL"))?;
        let out_path = spool.join(format!("nosis-shell-{}-stdout", uuid::Uuid::new_v4()));
        let err_path = spool.join(format!("nosis-shell-{}-stderr", uuid::Uuid::new_v4()));
        let out = File::create(&out_path)?;
        let err = File::create(&err_path)?;
        let job = create_job(true)?;
        let process = spawn_process(
            None,
            command_line(program, args)?,
            cwd,
            env,
            [
                input.as_raw_handle(),
                out.as_raw_handle(),
                err.as_raw_handle(),
            ],
            Some(self.token.as_raw_handle()),
            &job,
        )?;
        let waiter = thread::spawn(move || {
            let result = wait_for_exit(process);
            let _ = events.send(ProcessEvent::Exited);
            result
        });
        let (cancelled, timed_out) = wait_for_command(receiver, timeout);
        if cancelled || timed_out {
            terminate_job(&job);
        }
        let code = waiter.join().map_err(|_| "process wait failed")??;
        drop(job);
        drop((input, out, err));
        if input_path.exists() {
            let _ = fs::remove_file(input_path);
        }
        let a = capture_existing(out_path, locale_encoding)?;
        let b = capture_existing(err_path, locale_encoding)?;
        if cancelled {
            if let Some(spool) = a.1 {
                let _ = fs::remove_file(spool.path);
            }
            if let Some(spool) = b.1 {
                let _ = fs::remove_file(spool.path);
            }
            return Err("command cancelled".into());
        }
        Ok((code, a.0, b.0, timed_out, a.1, b.1))
    }

    fn close(mut self) -> io::Result<()> {
        drop(self.token);
        let mut failures = Vec::new();
        for mut lease in self.leases.drain(..).rev() {
            if let Err(error) = lease.release() {
                failures.push(error.to_string());
            }
        }
        if failures.is_empty() {
            Ok(())
        } else {
            Err(io::Error::other(format!(
                "Windows sandbox cleanup incomplete: {}",
                failures.join("; ")
            )))
        }
    }
}

fn capture_existing(path: PathBuf, locale_encoding: &str) -> io::Result<(String, Option<Spool>)> {
    super::output((path, 0), locale_encoding)
}
fn wide(value: &OsStr) -> Vec<u16> {
    value.encode_wide().chain(Some(0)).collect()
}
fn last_error(operation: &str) -> io::Error {
    io::Error::new(
        io::ErrorKind::Other,
        format!("{operation} failed with Windows error {}", unsafe {
            GetLastError()
        }),
    )
}
fn open_current_token(rights: u32) -> io::Result<OwnedHandle> {
    let mut token = null_mut();
    let process = unsafe { GetCurrentProcess() };
    if unsafe { OpenProcessToken(process, rights, &mut token) } == 0 {
        Err(last_error("OpenProcessToken"))
    } else {
        Ok(unsafe { OwnedHandle::from_raw_handle(token) })
    }
}
fn token_info(token: HANDLE, kind: i32) -> io::Result<Vec<u64>> {
    let mut n = 0;
    unsafe {
        GetTokenInformation(token, kind, null_mut(), 0, &mut n);
    }
    let mut b = vec![0u64; (n as usize + 7) / 8];
    if unsafe { GetTokenInformation(token, kind, b.as_mut_ptr().cast(), n, &mut n) } == 0 {
        Err(last_error("GetTokenInformation"))
    } else {
        Ok(b)
    }
}
fn sid_from_string(value: &str) -> io::Result<*mut core::ffi::c_void> {
    let v = wide(OsStr::new(value));
    let mut p = null_mut();
    if unsafe { ConvertStringSidToSidW(v.as_ptr(), &mut p) } == 0 {
        Err(last_error("ConvertStringSidToSidW"))
    } else {
        Ok(p)
    }
}
fn set_default_dacl(token: HANDLE, sids: &[*mut core::ffi::c_void]) -> io::Result<()> {
    let mut entries = sids
        .iter()
        .map(|sid| EXPLICIT_ACCESS_W {
            grfAccessPermissions: GENERIC_ALL,
            grfAccessMode: GRANT_ACCESS,
            grfInheritance: 0,
            Trustee: TRUSTEE_W {
                pMultipleTrustee: null_mut(),
                MultipleTrusteeOperation: 0,
                TrusteeForm: TRUSTEE_IS_SID,
                TrusteeType: TRUSTEE_IS_UNKNOWN,
                ptstrName: (*sid).cast(),
            },
        })
        .collect::<Vec<_>>();
    let mut acl = null_mut();
    if unsafe { SetEntriesInAclW(entries.len() as u32, entries.as_mut_ptr(), null(), &mut acl) }
        != 0
    {
        return Err(last_error("SetEntriesInAclW(TokenDefaultDacl)"));
    }
    #[repr(C)]
    struct DefaultDacl {
        acl: *mut core::ffi::c_void,
    }
    let info = DefaultDacl { acl: acl.cast() };
    let result = unsafe {
        SetTokenInformation(
            token,
            TokenDefaultDacl,
            (&info as *const DefaultDacl).cast(),
            std::mem::size_of_val(&info) as u32,
        )
    };
    unsafe {
        LocalFree(acl.cast());
    }
    if result == 0 {
        Err(last_error("SetTokenInformation(TokenDefaultDacl)"))
    } else {
        Ok(())
    }
}
fn enable_privilege(token: HANDLE, name: &str) -> io::Result<()> {
    let name = wide(OsStr::new(name));
    let mut luid: LUID = unsafe { std::mem::zeroed() };
    if unsafe { LookupPrivilegeValueW(null(), name.as_ptr(), &mut luid) } == 0 {
        return Err(last_error("LookupPrivilegeValueW"));
    }
    let privileges = TOKEN_PRIVILEGES {
        PrivilegeCount: 1,
        Privileges: [LUID_AND_ATTRIBUTES {
            Luid: luid,
            Attributes: SE_PRIVILEGE_ENABLED,
        }],
    };
    unsafe {
        SetLastError(0);
    }
    if unsafe { AdjustTokenPrivileges(token, 0, &privileges, 0, null_mut(), null_mut()) } == 0 {
        Err(last_error("AdjustTokenPrivileges"))
    } else if unsafe { GetLastError() } != 0 {
        Err(last_error("AdjustTokenPrivileges"))
    } else {
        Ok(())
    }
}
fn capability_sid(path: &Path, temp: bool, nonce: &str) -> String {
    use sha2::{Digest, Sha256};
    let mut h = Sha256::new();
    h.update(if temp {
        &b"temp\0"[..]
    } else {
        &b"workspace\0"[..]
    });
    h.update(path.to_string_lossy().to_lowercase().as_bytes());
    h.update(nonce.as_bytes());
    let x = h.finalize();
    let a = u32::from_le_bytes(x[0..4].try_into().unwrap()) % (2u32.pow(30) - 1) + 1;
    let b = u32::from_le_bytes(x[4..8].try_into().unwrap()) % (2u32.pow(30) - 1) + 1;
    format!("S-1-4-{a}-{b}{}", if temp { "-1" } else { "" })
}

#[derive(Clone, Serialize, Deserialize, PartialEq)]
struct Owner {
    id: String,
    pid: u32,
    process_started: u64,
}

impl Owner {
    fn new(lease: Option<&WorkspaceLease>) -> io::Result<Self> {
        let (pid, id) = match lease {
            Some(lease) => (lease.pid, lease.id.clone()),
            None => (
                unsafe { GetCurrentProcessId() },
                uuid::Uuid::new_v4().to_string(),
            ),
        };
        let process_started = process_identity(pid)?
            .ok_or_else(|| io::Error::other("cannot identify sandbox lease owner"))?;
        Ok(Self {
            id,
            pid,
            process_started,
        })
    }

    fn active(&self) -> bool {
        // A process we cannot query may still hold the capability.
        process_identity(self.pid).map_or(true, |start| start == Some(self.process_started))
    }
}

#[derive(Serialize, Deserialize)]
struct LeaseRecord {
    path: PathBuf,
    sid: String,
    owners: Vec<Owner>,
    granted: bool,
    temporary: bool,
}

fn lease_key(path: &Path) -> String {
    use sha2::{Digest, Sha256};
    format!(
        "{:x}",
        Sha256::digest(path.to_string_lossy().to_lowercase().as_bytes())
    )
}

struct CapabilityMutex(HANDLE);
impl CapabilityMutex {
    fn acquire(key: &str, timeout: u32) -> io::Result<Option<Self>> {
        let name = wide(OsStr::new(&format!("Local\\NosisCapability-{key}")));
        let handle = unsafe { CreateMutexW(null(), 0, name.as_ptr()) };
        if handle.is_null() {
            return Err(last_error("CreateMutexW"));
        }
        let status = unsafe { WaitForSingleObject(handle, timeout) };
        if status != WAIT_OBJECT_0 && status != WAIT_ABANDONED {
            unsafe {
                CloseHandle(handle);
            }
            if status == WAIT_TIMEOUT {
                return Ok(None);
            }
            return Err(last_error("WaitForSingleObject(CapabilityMutex)"));
        }
        Ok(Some(Self(handle)))
    }
}
impl Drop for CapabilityMutex {
    fn drop(&mut self) {
        unsafe {
            ReleaseMutex(self.0);
            CloseHandle(self.0);
        }
    }
}

fn lease_directory() -> PathBuf {
    std::env::temp_dir().join("nosis-workspace-leases")
}
fn process_identity(pid: u32) -> io::Result<Option<u64>> {
    const ERROR_INVALID_PARAMETER: u32 = 87;
    let handle = unsafe { OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if handle.is_null() {
        let error = unsafe { GetLastError() };
        return if error == ERROR_INVALID_PARAMETER {
            Ok(None)
        } else {
            Err(io::Error::from_raw_os_error(error as i32))
        };
    }
    let status = unsafe { WaitForSingleObject(handle, 0) };
    if status == WAIT_OBJECT_0 {
        unsafe {
            CloseHandle(handle);
        }
        return Ok(None);
    }
    if status != WAIT_TIMEOUT {
        unsafe {
            CloseHandle(handle);
        }
        return Err(last_error("WaitForSingleObject(ProcessIdentity)"));
    }
    let mut created: FILETIME = unsafe { std::mem::zeroed() };
    let mut exited: FILETIME = unsafe { std::mem::zeroed() };
    let mut kernel: FILETIME = unsafe { std::mem::zeroed() };
    let mut user: FILETIME = unsafe { std::mem::zeroed() };
    let ok = unsafe { GetProcessTimes(handle, &mut created, &mut exited, &mut kernel, &mut user) };
    unsafe {
        CloseHandle(handle);
    }
    if ok == 0 {
        return Err(last_error("GetProcessTimes"));
    }
    Ok(Some(
        ((created.dwHighDateTime as u64) << 32) | created.dwLowDateTime as u64,
    ))
}
fn marker_read(path: &Path) -> io::Result<Option<LeaseRecord>> {
    match fs::read(path) {
        Ok(data) => Ok(Some(
            serde_json::from_slice(&data).map_err(io::Error::other)?,
        )),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error),
    }
}
fn marker_write(path: &Path, record: &LeaseRecord) -> io::Result<()> {
    let pending = path.with_extension("tmp");
    let result = (|| {
        fs::write(
            &pending,
            serde_json::to_vec(record).map_err(io::Error::other)?,
        )?;
        let pending_wide = wide(pending.as_os_str());
        let path_wide = wide(path.as_os_str());
        if unsafe {
            MoveFileExW(
                pending_wide.as_ptr(),
                path_wide.as_ptr(),
                MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
            )
        } == 0
        {
            return Err(last_error("MoveFileExW(CapabilityLease)"));
        }
        Ok(())
    })();
    let _ = fs::remove_file(&pending);
    result
}

struct Lease {
    marker: PathBuf,
    owner: Option<Owner>,
}

impl Lease {
    fn release(&mut self) -> io::Result<()> {
        let Some(owner) = self.owner.take() else {
            return Ok(());
        };
        release_lease(&self.marker, Some(&owner))
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        let _ = self.release();
    }
}

#[derive(Deserialize)]
pub(super) struct ReleaseWorkspace {
    workspace: PathBuf,
    lease: WorkspaceLease,
}

pub(super) fn release_workspace(request: ReleaseWorkspace) -> io::Result<()> {
    let key = lease_key(&request.workspace);
    let marker = lease_directory().join(format!("{key}.json"));
    release_lease(&marker, Some(&Owner::new(Some(&request.lease))?))
}

fn release_lease(marker: &Path, owner: Option<&Owner>) -> io::Result<()> {
    let key = marker.file_stem().unwrap().to_string_lossy();
    // Opportunistic recovery never waits behind another workspace's ACL update.
    let Some(_guard) = CapabilityMutex::acquire(&key, if owner.is_some() { INFINITE } else { 0 })?
    else {
        return Ok(());
    };
    let Some(record) = marker_read(marker)? else {
        return Ok(());
    };
    release_lease_locked(marker, record, owner)
}

fn release_lease_locked(
    marker: &Path,
    mut record: LeaseRecord,
    owner: Option<&Owner>,
) -> io::Result<()> {
    let count = record.owners.len();
    record
        .owners
        .retain(|entry| Some(entry) != owner && entry.active());
    if !record.owners.is_empty() {
        if record.owners.len() != count {
            marker_write(marker, &record)?;
        }
        return Ok(());
    }
    // Persist the last release before touching the DACL, so interrupted
    // cleanup can be finished by a later helper.
    marker_write(marker, &record)?;
    let path = &record.path;
    if path.try_exists()? {
        let attrs = unsafe { GetFileAttributesW(wide(path.as_os_str()).as_ptr()) };
        if attrs == INVALID_FILE_ATTRIBUTES || attrs & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return Err(io::Error::other("invalid sandbox lease directory"));
        }
        if record.temporary
            && path.parent() == Some(dunce::canonicalize(std::env::temp_dir())?.as_path())
            && path
                .file_name()
                .and_then(OsStr::to_str)
                .is_some_and(|s| s.starts_with("nosis-sandbox-tmp-"))
        {
            fs::remove_dir_all(path)?;
        } else {
            let sid = OwnedSid(sid_from_string(&record.sid)?);
            acl_update(path, sid.0, false)?;
        }
    }
    fs::remove_file(marker)
}

fn cleanup_stale_leases() -> io::Result<()> {
    let directory = lease_directory();
    fs::create_dir_all(&directory)?;
    for entry in fs::read_dir(directory)? {
        let marker = entry?.path();
        if marker.extension().and_then(OsStr::to_str) != Some("json") {
            continue;
        }
        let Some(key) = marker.file_stem().and_then(OsStr::to_str) else {
            continue;
        };
        // marker_write replaces the file without delete sharing, so never read
        // a live marker without holding the same per-workspace lock.
        let Some(_guard) = CapabilityMutex::acquire(key, 0)? else {
            continue;
        };
        match marker_read(&marker) {
            Ok(Some(record)) => {
                if !record.owners.iter().any(Owner::active) {
                    release_lease_locked(&marker, record, None)?;
                }
            }
            Ok(None) => {}
            Err(_) => fs::remove_file(&marker)?,
        }
    }
    Ok(())
}

fn acquire_lease(
    path: &Path,
    persistent: Option<&WorkspaceLease>,
    temporary: bool,
    leases: &mut Vec<Lease>,
) -> io::Result<OwnedSid> {
    let key = lease_key(path);
    let marker = lease_directory().join(format!("{key}.json"));
    let owner = Owner::new(persistent)?;
    let _guard = CapabilityMutex::acquire(&key, INFINITE)?.unwrap();
    let mut record = marker_read(&marker)?.unwrap_or_else(|| LeaseRecord {
        path: path.to_owned(),
        sid: capability_sid(path, temporary, &uuid::Uuid::new_v4().to_string()),
        owners: Vec::new(),
        granted: false,
        temporary,
    });
    let sid = OwnedSid(sid_from_string(&record.sid)?);
    if !record.owners.contains(&owner) {
        record.owners.push(owner.clone());
        if record.owners.len() == 1 {
            record.granted = false;
        }
        marker_write(&marker, &record)?;
    }
    if !record.granted {
        acl_update(path, sid.0, true)?;
        record.granted = true;
        marker_write(&marker, &record)?;
    }
    if persistent.is_none() {
        leases.push(Lease {
            marker,
            owner: Some(owner),
        });
    }
    Ok(sid)
}

fn validate_workspace(path: &Path) -> io::Result<()> {
    let p = wide(path.as_os_str());
    let h = unsafe {
        CreateFileW(
            p.as_ptr(),
            FILE_GENERIC_WRITE | WRITE_DAC,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            null(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            null_mut(),
        )
    };
    if h as isize == -1 {
        Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!(
                "Cannot prepare Windows workspace sandbox at '{}': current user must be able to write to the directory and change its permissions (WRITE_DAC). Select a directory you own and can modify instead of a protected directory or drive root. The command was not executed. Windows error: {}.",
                path.display(),
                unsafe { GetLastError() }
            ),
        ))
    } else {
        unsafe { CloseHandle(h) };
        Ok(())
    }
}
fn acl_update(path: &Path, sid: *mut core::ffi::c_void, add: bool) -> io::Result<()> {
    let p = wide(path.as_os_str());
    let mut old = null_mut();
    let mut desc = null_mut();
    let r = unsafe {
        GetNamedSecurityInfoW(
            p.as_ptr(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION,
            null_mut(),
            null_mut(),
            &mut old,
            null_mut(),
            &mut desc,
        )
    };
    if r != 0 {
        return Err(io::Error::from_raw_os_error(r as i32));
    }
    let trustee = TRUSTEE_W {
        pMultipleTrustee: null_mut(),
        MultipleTrusteeOperation: 0,
        TrusteeForm: TRUSTEE_IS_SID,
        TrusteeType: TRUSTEE_IS_UNKNOWN,
        ptstrName: sid.cast(),
    };
    let entry = EXPLICIT_ACCESS_W {
        grfAccessPermissions: if add { WORKSPACE_GRANT } else { 0 },
        grfAccessMode: if add { GRANT_ACCESS } else { REVOKE_ACCESS },
        grfInheritance: SUB_CONTAINERS_AND_OBJECTS_INHERIT,
        Trustee: trustee,
    };
    let mut new = null_mut();
    let r = unsafe { SetEntriesInAclW(1, &entry, old, &mut new) };
    if r == 0 {
        let r = unsafe {
            SetNamedSecurityInfoW(
                p.as_ptr(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                null_mut(),
                null_mut(),
                new,
                null_mut(),
            )
        };
        unsafe {
            LocalFree(new.cast());
            LocalFree(desc.cast());
        }
        if r == 0 {
            Ok(())
        } else {
            Err(io::Error::from_raw_os_error(r as i32))
        }
    } else {
        unsafe {
            LocalFree(desc.cast());
        }
        Err(io::Error::from_raw_os_error(r as i32))
    }
}
fn create_job(kill_on_close: bool) -> io::Result<OwnedHandle> {
    let job = unsafe { CreateJobObjectW(null(), null()) };
    if job.is_null() {
        return Err(last_error("CreateJobObjectW"));
    }
    let job = unsafe { OwnedHandle::from_raw_handle(job) };
    if kill_on_close {
        let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if unsafe {
            SetInformationJobObject(
                job.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of_val(&limits) as u32,
            )
        } == 0
        {
            return Err(last_error("SetInformationJobObject"));
        }
    }
    Ok(job)
}

fn duplicate_inheritable(handle: HANDLE) -> io::Result<OwnedHandle> {
    let process = unsafe { GetCurrentProcess() };
    let mut duplicate = null_mut();
    if unsafe {
        DuplicateHandle(
            process,
            handle,
            process,
            &mut duplicate,
            0,
            1,
            DUPLICATE_SAME_ACCESS,
        )
    } == 0
    {
        return Err(last_error("DuplicateHandle"));
    }
    Ok(unsafe { OwnedHandle::from_raw_handle(duplicate) })
}

fn spawn_process(
    application: Option<&Path>,
    mut command: Vec<u16>,
    cwd: &Path,
    env: &HashMap<String, String>,
    [stdin, stdout, stderr]: [HANDLE; 3],
    token: Option<HANDLE>,
    job: &OwnedHandle,
) -> io::Result<OwnedHandle> {
    // The helper's protocol pipes can also be inheritable. List only the
    // command's stdio, without changing inheritance on the original handles.
    let stdio = [
        duplicate_inheritable(stdin)?,
        duplicate_inheritable(stdout)?,
        duplicate_inheritable(stderr)?,
    ];
    let handles = stdio.each_ref().map(AsRawHandle::as_raw_handle);
    let env_block = environment_block(env);
    let application = application.map(|path| wide(path.as_os_str()));
    let application = application.as_ref().map_or(null(), |path| path.as_ptr());
    let cwd = wide(cwd.as_os_str());

    let mut size = 0;
    unsafe {
        InitializeProcThreadAttributeList(null_mut(), 1, 0, &mut size);
    }
    let mut attr_mem = vec![0u128; size.div_ceil(16)];
    let attr = attr_mem.as_mut_ptr().cast();
    if unsafe { InitializeProcThreadAttributeList(attr, 1, 0, &mut size) } == 0 {
        return Err(last_error("InitializeProcThreadAttributeList"));
    }
    let created = (|| {
        if unsafe {
            UpdateProcThreadAttribute(
                attr,
                0,
                PROC_THREAD_ATTRIBUTE_HANDLE_LIST as usize,
                handles.as_ptr().cast(),
                std::mem::size_of_val(&handles),
                null_mut(),
                null(),
            )
        } == 0
        {
            return Err(last_error("UpdateProcThreadAttribute"));
        }
        let mut startup: STARTUPINFOEXW = unsafe { std::mem::zeroed() };
        startup.StartupInfo.cb = std::mem::size_of::<STARTUPINFOEXW>() as u32;
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
        [
            startup.StartupInfo.hStdInput,
            startup.StartupInfo.hStdOutput,
            startup.StartupInfo.hStdError,
        ] = handles;
        startup.lpAttributeList = attr;
        let startup = (&startup as *const STARTUPINFOEXW).cast();
        let flags = CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT;
        let mut info: PROCESS_INFORMATION = unsafe { std::mem::zeroed() };
        let (result, operation) = unsafe {
            if let Some(token) = token {
                (
                    CreateProcessAsUserW(
                        token,
                        application,
                        command.as_mut_ptr(),
                        null(),
                        null(),
                        1,
                        flags | CREATE_NEW_PROCESS_GROUP,
                        env_block.as_ptr().cast(),
                        cwd.as_ptr(),
                        startup,
                        &mut info,
                    ),
                    "CreateProcessAsUserW",
                )
            } else {
                (
                    CreateProcessW(
                        application,
                        command.as_mut_ptr(),
                        null(),
                        null(),
                        1,
                        flags,
                        env_block.as_ptr().cast(),
                        cwd.as_ptr(),
                        startup,
                        &mut info,
                    ),
                    "CreateProcessW",
                )
            }
        };
        if result == 0 {
            Err(last_error(operation))
        } else {
            Ok(info)
        }
    })();
    unsafe {
        DeleteProcThreadAttributeList(attr);
    }
    let info = created?;
    let process = unsafe { OwnedHandle::from_raw_handle(info.hProcess) };
    let thread = unsafe { OwnedHandle::from_raw_handle(info.hThread) };
    if unsafe { AssignProcessToJobObject(job.as_raw_handle(), process.as_raw_handle()) } == 0 {
        let error = last_error("AssignProcessToJobObject");
        unsafe {
            TerminateProcess(process.as_raw_handle(), 1);
        }
        return Err(error);
    }
    if unsafe { ResumeThread(thread.as_raw_handle()) } == u32::MAX {
        let error = last_error("ResumeThread");
        terminate_job(job);
        return Err(error);
    }
    Ok(process)
}

fn host_application(program: &str, env: &HashMap<String, String>) -> io::Result<PathBuf> {
    if program.is_empty() || program.contains('\0') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid executable name",
        ));
    }
    let mut executable = PathBuf::from(program);
    if executable.components().count() != 1 || executable.has_root() {
        if !program.to_ascii_lowercase().ends_with(".exe") {
            let with_suffix = PathBuf::from(format!("{program}.exe"));
            if with_suffix.is_file() {
                return std::path::absolute(with_suffix);
            }
        }
        return std::path::absolute(executable);
    }
    if !program.contains('.') {
        executable.set_extension("exe");
    }

    let path = env.iter().find(|(key, _)| key.eq_ignore_ascii_case("PATH"));
    let helper = std::env::current_exe()?;
    let system_root = std::env::var_os("SystemRoot").map(PathBuf::from);
    let parent_path = std::env::var_os("PATH");
    path.into_iter()
        .flat_map(|(_, value)| std::env::split_paths(value))
        .chain(helper.parent().map(Path::to_path_buf))
        .chain(system_root.as_ref().map(|root| root.join("System32")))
        .chain(system_root)
        .chain(parent_path.iter().flat_map(std::env::split_paths))
        .filter(|dir| !dir.as_os_str().is_empty())
        .map(|dir| dir.join(&executable))
        .find(|candidate| candidate.is_file())
        .map(std::path::absolute)
        .transpose()?
        .ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::NotFound,
                format!("executable not found: {program}"),
            )
        })
}
fn environment_block(env: &HashMap<String, String>) -> Vec<u16> {
    let mut entries = env
        .iter()
        .map(|(k, v)| (k.to_uppercase(), format!("{k}={v}")))
        .collect::<Vec<_>>();
    entries.sort_by(|a, b| a.0.cmp(&b.0));
    let text = entries
        .into_iter()
        .map(|x| x.1)
        .collect::<Vec<_>>()
        .join("\0");
    text.encode_utf16().chain([0, 0]).collect()
}
fn command_line(program: &str, args: &[String]) -> io::Result<Vec<u16>> {
    if program.contains('\0') || args.iter().any(|arg| arg.contains('\0')) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "command contains a NUL character",
        ));
    }
    let mut all = vec![program.to_owned()];
    all.extend(args.iter().cloned());
    let mut out = String::new();
    for (i, arg) in all.iter().enumerate() {
        if i > 0 {
            out.push(' ')
        }
        out.push_str(&quote_arg(arg));
    }
    Ok(out.encode_utf16().chain(Some(0)).collect())
}
fn batch_command_line(script: &Path, args: &[String]) -> io::Result<Vec<u16>> {
    let script = script.to_string_lossy();
    if script.contains(['\0', '"', '^', '%'])
        || args.iter().any(|arg| arg.contains(['\0', '\r', '\n']))
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid batch script path or argument",
        ));
    }
    let mut command = format!("cmd.exe /e:on /v:off /d /c \"\"{script}\"");
    for arg in args {
        command.push(' ');
        let quoted = arg.is_empty()
            || arg.ends_with('\\')
            || arg.chars().any(|ch| {
                ch.is_control()
                    || (ch.is_ascii()
                        && !ch.is_ascii_alphanumeric()
                        && !r"#$*+-./:?@\_".contains(ch))
            });
        if quoted {
            command.push('"');
        }
        let mut backslashes = 0;
        for ch in arg.chars() {
            match ch {
                '\\' => backslashes += 1,
                '"' => {
                    command.extend(std::iter::repeat_n('\\', backslashes));
                    command.push('"');
                    backslashes = 0;
                }
                '%' => {
                    // Insert an empty expansion to prevent cmd from expanding the argument.
                    command.push_str("%%cd:~,");
                    backslashes = 0;
                }
                _ => backslashes = 0,
            }
            command.push(ch);
        }
        if quoted {
            command.extend(std::iter::repeat_n('\\', backslashes));
            command.push('"');
        }
    }
    command.push('"');
    Ok(command.encode_utf16().chain(Some(0)).collect())
}
fn quote_arg(arg: &str) -> String {
    if !arg.is_empty() && !arg.chars().any(|c| c == ' ' || c == '\t' || c == '"') {
        return arg.to_owned();
    }
    let mut out = String::from("\"");
    let mut slashes = 0;
    for c in arg.chars() {
        if c == '\\' {
            slashes += 1
        } else if c == '"' {
            out.push_str(&"\\".repeat(slashes * 2 + 1));
            out.push('"');
            slashes = 0
        } else {
            out.push_str(&"\\".repeat(slashes));
            slashes = 0;
            out.push(c)
        }
    }
    out.push_str(&"\\".repeat(slashes * 2));
    out.push('"');
    out
}
