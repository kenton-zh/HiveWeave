"""ConfinedRunner —— CreateProcessAsUserW + Job + 排空模型（spec §4.13/§5.4）。

命令分流（§5.4 v3 重设计，活锁根治）：
- 前台命令（timeout 有限或输出预期收敛）：有界排空池，PeekNamedPipe 50ms
  节拍排空 + WaitForSingleObject 超时击杀。长驻命令**永不进有界池**。
- 长驻命令（dev server / unbounded job）：单个全局 watcher 线程轮询全部
  活跃 job（§5.4 的 watcher 线程形态），输出滚动缓冲，**零有界池占用**。

句柄纪律（§4.13 / §5.4 H3）：
- 仅 stdio 子进程端三句柄设 INHERIT；其余句柄一律不设。
- 继承窗口用全局锁严格串行化（§4.13 二选一方案）—— 多 agent 并发 spawn
  时，in-flight 其他命令的可继承子端句柄不得被错误继承（管道 EOF 语义互吞）。
- 失败分支六句柄关闭配对进 try/finally（对齐 DSH "six-close contract"）；
  Job 句柄若被孙进程继承 = 后端死后 job 不销毁、B13 失效。
"""

from __future__ import annotations

import asyncio
import ctypes
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import IO, Any
from ctypes import wintypes

try:  # pragma: no cover - branch 由平台决定
    import pywintypes
    import win32con
    import win32event
    import win32file
    import win32job
    import win32pipe
    import win32process
    import win32security
except ImportError:  # non-Windows
    pywintypes = None
    win32con = win32event = win32file = win32job = None
    win32pipe = win32process = win32security = None

from hiveweave.services.acl_sandbox.errors import SandboxUnavailableError
from hiveweave.util.subprocess_decode import decode_subprocess_output

import structlog

_log = structlog.get_logger(__name__)

CREATE_SUSPENDED = win32con.CREATE_SUSPENDED if win32con is not None else 0
STARTF_USESTDHANDLES = win32con.STARTF_USESTDHANDLES if win32con is not None else 0
# frozen EXE 是 GUI 子系统进程（console=False），自身无控制台：受限子进程若
# 不带 USESHOWWINDOW|SW_HIDE，conhost 每次都新开一个可见控制台窗口（闪黑框，
# 命令结束才消失——2026-09-07 EXE 首包实锤）。与 util/win_subprocess 同款
# 语义：用 SW_HIDE 而非 CREATE_NO_WINDOW，孙进程（node/git/uv）继承的是
# 隐藏控制台，整棵进程树都不出窗。
STARTF_USESHOWWINDOW = win32con.STARTF_USESHOWWINDOW if win32con is not None else 0
SW_HIDE = win32con.SW_HIDE if win32con is not None else 0
HANDLE_FLAG_INHERIT = win32con.HANDLE_FLAG_INHERIT if win32con is not None else 0
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_JOB_MEMORY = (
    win32job.JOB_OBJECT_LIMIT_JOB_MEMORY if win32job is not None else 0x200
)
_JOB_INFO_CLASS = 9  # JobObjectExtendedLimitInformation
# win32process.STILL_ACTIVE：进程未退出时 GetExitCodeProcess 返回的哨兵码。
# 手写数值 —— non-Windows 分支 win32process 为 None，模块导入期不能取属性。
_STILL_ACTIVE = 259


def _require() -> None:
    if win32process is None:
        raise SandboxUnavailableError(
            "ACL sandbox requires Windows (pywin32 unavailable) on this platform",
            platform_side=True,
        )


def _set_inherit(handle, inherit: bool) -> None:
    if sys.platform != "win32":
        return
    ctypes.windll.kernel32.SetHandleInformation(
        int(handle), HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT if inherit else 0)


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _JOBOBJECT_BASIC_LIMIT(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _job_memory_limit_bytes() -> int:
    """读取受限 Job 内存上限（字节）；0 表示禁用。"""
    try:
        from hiveweave.config import settings

        mb = int(getattr(settings, "sandbox_job_memory_limit_mb", 4096) or 0)
    except Exception:
        mb = 4096
    return max(0, mb) * 1024 * 1024


def _query_job_peak_memory(job) -> int | None:
    """关闭 Job 前读取整树 PeakJobMemoryUsed（字节）；失败/非 Windows 返回 None。"""
    if job is None or sys.platform != "win32":
        return None
    try:
        info = _JOBOBJECT_EXTENDED_LIMIT()
        ok = ctypes.windll.kernel32.QueryInformationJobObject(
            int(job),
            _JOB_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        if not ok:
            return None
        return int(info.PeakJobMemoryUsed)
    except Exception:
        return None


def _make_kill_on_close_job(memory_limit_bytes: int | None = None):
    """KILL_ON_CLOSE + 可选整树 JOB_MEMORY 上限 Job（win32job + ctypes）。"""
    if sys.platform != "win32":
        raise SandboxUnavailableError(
            "ACL sandbox job objects require Windows", platform_side=True
        )
    job = win32job.CreateJobObject(None, "")
    info = _JOBOBJECT_EXTENDED_LIMIT()
    flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    limit_bytes = (
        _job_memory_limit_bytes()
        if memory_limit_bytes is None
        else max(0, int(memory_limit_bytes))
    )
    if limit_bytes > 0:
        flags |= JOB_OBJECT_LIMIT_JOB_MEMORY
        info.JobMemoryLimit = limit_bytes
    info.BasicLimitInformation.LimitFlags = flags
    ok = ctypes.windll.kernel32.SetInformationJobObject(
        int(job), _JOB_INFO_CLASS, ctypes.byref(info), ctypes.sizeof(info))
    if not ok:
        job.Close()
        raise SandboxUnavailableError(
            "SetInformationJobObject(KILL_ON_JOB_CLOSE) failed",
            api_name="SetInformationJobObject")
    return job


def _drain_pipe(read_handle, buf: list[bytes]) -> None:
    """PeekNamedPipe 非阻塞读尽管道。断管/无数据异常一律吞掉（EOF 语义）。"""
    try:
        while True:
            _hr, total, _ = win32pipe.PeekNamedPipe(read_handle, 0)
            if total == 0:
                return
            _hr, data = win32file.ReadFile(read_handle, total)
            if data:
                buf.append(data)
    except pywintypes.error:
        return


def _close_many(*handles) -> None:
    for h in handles:
        if h is None:
            continue
        try:
            h.Close()
        except Exception:
            pass


class _Spawned:
    # P1-1（TEST_DSH_93）：disk_guard 的事实对象挂在本属性上。缺这个槽 ⇒
    # setattr 抛 AttributeError 被 disk_guard 吞掉 ⇒ run_steps 三列恒 NULL
    # （受限 spawn 路径，实测 0/133）。槽名必须与 disk_guard._FACTS_ATTR
    # 一致（测试有防漂移绊线）。
    __slots__ = (
        "h_proc", "pid", "job", "out_r", "err_r",
        "_hiveweave_disk_facts",
    )

    def __init__(self, h_proc, pid, job, out_r, err_r):
        self.h_proc = h_proc
        self.pid = pid
        self.job = job
        self.out_r = out_r
        self.err_r = err_r
        self._hiveweave_disk_facts = None

    def close(self) -> None:
        _close_many(self.h_proc, self.job, self.out_r, self.err_r)


# 继承窗口串行化锁（§4.13）：管道创建 → CreateProcessAsUser 之间必须独占。
_SPAWN_INHERIT_LOCK = threading.Lock()


def _spawn_sync(token, command: str | None = None, cwd: str = ".", env: dict | None = None, *, argv: list[str] | None = None) -> _Spawned:
    """受限 spawn：匿名管道 + CreateProcessAsUserW + KILL_ON_CLOSE Job。

    同步阻塞（微秒级）+ 继承窗口全局串行。子进程以 CREATE_SUSPENDED 启动，
    AssignProcessToJobObject 后 ResumeThread —— 避免子进程抢先 fork 孙进程
    逃逸出 Job。

    E10（argv 化）：传 ``argv`` 时逐元素按 CommandLineToArgvW 规则引用
    （修剥引号根因）；不传则沿用整串 ``command``（兼容 sentinel/game_time）。
    """
    _require()
    sa = win32security.SECURITY_ATTRIBUTES()
    sa.bInheritHandle = 1
    if argv is not None:
        from hiveweave.services.acl_sandbox.integration import quote_windows_argv

        command = quote_windows_argv(argv)
    elif command is None:
        command = ""
    with _SPAWN_INHERIT_LOCK:
        out_r, out_w = win32pipe.CreatePipe(sa, 0)
        err_r, err_w = win32pipe.CreatePipe(sa, 0)
        in_r, in_w = win32pipe.CreatePipe(sa, 0)
        _set_inherit(out_w, True)
        _set_inherit(err_w, True)
        _set_inherit(in_r, True)
        _set_inherit(out_r, False)
        _set_inherit(err_r, False)
        _set_inherit(in_w, False)

        job = _make_kill_on_close_job()
        si = win32process.STARTUPINFO()
        si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
        si.wShowWindow = SW_HIDE
        si.hStdInput = in_r
        si.hStdOutput = out_w
        si.hStdError = err_w

        h_proc = h_thread = None
        pid: int | None = None
        # ⚠ 2026-09-17 第四轮审计 MEDIUM：try 块**只包 `CreateProcessAsUser`**
        # 这一次调用。修复前它连着 `_set_inherit` / `AssignProcessToJobObject` /
        # `ResumeThread` 一起包，任何一个抛非 Win32 异常（如 `TypeError` —— 真的
        # 代码 bug）都会被贴上 `api_name="CreateProcessAsUserW"` ⇒
        # `is_platform_side` 判 True ⇒ 真 bug 被说成平台侧（审计已实测复现）。
        # 归因精度：只有 `CreateProcessAsUser` 失败才配叫那个 API 名。
        try:
            h_proc, h_thread, pid, _tid = win32process.CreateProcessAsUser(
                token, None, command, None, None, 1,
                CREATE_SUSPENDED, env, cwd, si)
        except Exception as e:
            _close_many(in_r, in_w, out_r, out_w, err_r, err_w,
                        h_thread, h_proc, job)
            raise SandboxUnavailableError(
                f"CreateProcessAsUser failed: {e}",
                api_name="CreateProcessAsUserW")
        # 以下三步是**兄弟调用**，各自失败有自己的语义 —— 必须移出上面的 try，
        # 否则归因被上一条的 api_name 冒领。
        try:
            # §5.4 H3：进程/线程句柄不设 INHERIT —— 否则孙进程继承后，Job
            # 句柄/进程句柄泄漏（B13 失效面）+ 句柄引用被拉长。
            _set_inherit(h_proc, False)
            _set_inherit(h_thread, False)
            win32job.AssignProcessToJobObject(job, h_proc)
            win32process.ResumeThread(h_thread)
        except Exception as e:
            # 进程**已创建**（executed=True 面）但未接进 Job ⇒ 必须杀掉，
            # 否则无 KILL_ON_CLOSE 的孤儿进程逃逸出 job。
            try:
                win32job.TerminateJobObject(job, 1)
            except Exception:
                pass
            _close_many(in_r, in_w, out_r, out_w, err_r, err_w,
                        h_thread, h_proc, job)
            # 归因：Job 装配/恢复线程失败**不一定是平台侧** —— `_set_inherit`
            # 走的是 `ctypes.windll.kernel32`（`TypeError`/`AttributeError`
            # 属真代码 bug 的形态），`AssignProcessToJobObject`/`ResumeThread`
            # 的是 pywin32 调用。构造点无法区分"平台设施坏了"与"我们传错了
            # 参数"，故**不表态**（默认 False ⇒ outcome_unknown），
            # 不冒充 `CreateProcessAsUserW`。
            raise SandboxUnavailableError(
                f"job/thread setup after CreateProcessAsUser failed: {e}") from e
        # 父进程侧关闭子进程端（EOF 语义）+ 子进程侧读端
        _close_many(in_r, in_w, out_w, err_w, h_thread)
    return _Spawned(h_proc, pid, job, out_r, err_r)


def _spawned_alive(spawned: "_Spawned") -> bool:
    """受限进程的存活判据（注入给 ``disk_guard`` 用）。

    ⚠ 为什么必须注入：受限 spawn 返回的是**句柄包装**（``_Spawned``），既没有
    ``poll()`` 也没有 ``returncode`` ⇒ ``disk_guard`` 自带的判据会一律读成
    「已退出」，监控**静默失效**（失效方向还是「以为死了」⇒ 不再巡检查卷）。
    """
    try:
        return (
            win32event.WaitForSingleObject(spawned.h_proc, 0)
            != win32event.WAIT_OBJECT_0
        )
    except Exception:  # noqa: BLE001 —— 句柄已关/无效 ⇒ 视为已退出（保守：不再 kill）
        return False


class ConfinedRunner:
    """受限命令执行器：前台有界池 + 长驻全局 watcher。"""

    def __init__(self, max_workers: int = 32):
        self._drain_pool = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="acl-drain")

    def shutdown(self) -> None:
        self._drain_pool.shutdown(wait=False, cancel_futures=True)

    # ── 前台命令 ────────────────────────────────────────────
    async def run_foreground(
        self, token, command: str | None = None, cwd: str = ".", env: dict | None = None,
        timeout_s: float | None = None, *, argv: list[str] | None = None,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._drain_pool,
            self._run_foreground_sync, token, command, cwd, env, timeout_s, argv,
        )

    def _run_foreground_sync(self, token, command, cwd, env, timeout_s, argv=None) -> dict[str, Any]:
        spawned = _spawn_sync(token, command, cwd, env, argv=argv)
        # I1（2026-09-27，报告 P0-0）：**受限路径也必须挂卷监控**。
        #
        # 为什么这是必须的（独立审计 ①-1 抓出的缺口）：受限 spawn 走
        # `CreateProcessAsUserW`，**完全绕过** `util/win_subprocess` 那个 spawn
        # 漏斗 ⇒ 只在漏斗上挂护栏，会漏掉**沙箱开启时**的全部 agent 命令 ——
        # 而被审事故的形态（叶子跑 `python -m unittest discover` 写满宿主卷
        # 188 GB 到 ENOSPC，平台自身 92 分钟写不进库）**正是这一类**。
        # 「护栏挂在唯一漏斗上」这句话在沙箱开启时不成立。
        #
        # `is_alive` / `pid` 必须显式传：`_Spawned` 不支持 poll()/returncode。
        from hiveweave.services import disk_guard

        disk_guard.watch(
            spawned,
            cwd,
            is_alive=lambda: _spawned_alive(spawned),
            pid=spawned.pid,
        )
        timed_out = False
        start = time.monotonic()
        out_buf: list[bytes] = []
        err_buf: list[bytes] = []
        _disk_facts = None
        _peak_job_mem: int | None = None
        try:
            while True:
                rc = win32event.WaitForSingleObject(spawned.h_proc, 50)
                _drain_pipe(spawned.out_r, out_buf)
                _drain_pipe(spawned.err_r, err_buf)
                if rc == win32event.WAIT_OBJECT_0:
                    break
                if timeout_s and time.monotonic() - start > timeout_s:
                    timed_out = True
                    win32job.TerminateJobObject(spawned.job, 1)
                    win32event.WaitForSingleObject(spawned.h_proc, 3000)
                    break
            exit_code = win32process.GetExitCodeProcess(spawned.h_proc)
        finally:
            _peak_job_mem = _query_job_peak_memory(spawned.job)
            _mem_limit = _job_memory_limit_bytes()
            if (
                _peak_job_mem is not None
                and _mem_limit > 0
                and _peak_job_mem >= int(_mem_limit * 0.9)
            ):
                _log.warning(
                    "acl_sandbox.job_memory_near_or_at_limit",
                    peak_job_memory_bytes=_peak_job_mem,
                    job_memory_limit_bytes=_mem_limit,
                    exit_code=locals().get("exit_code"),
                )
            spawned.close()
            # 收尾必须无条件执行：不注销会话 + 不补终读数 = 三个正交事实位
            # 永远取不到（审计 ①-3：没有消费者的机制等于没有）。
            _disk_facts = disk_guard.finish(spawned)
        return {
            "exit_code": exit_code,
            # P6-a(TEST_DSH_62)：受限子进程按系统 ANSI 代码页写本地化报错，
            # utf-8/replace 直解会毁成 U+FFFD —— 统一走 decode_subprocess_output
            "stdout": decode_subprocess_output(b"".join(out_buf)),
            "stderr": decode_subprocess_output(b"".join(err_buf)),
            "timed_out": timed_out,
            **(
                {"peak_job_memory_bytes": _peak_job_mem}
                if _peak_job_mem is not None
                else {}
            ),
            # I1（2026-09-27）：三正交位**随回执上报**（受限侧同样要能看见
            # 「这一步写了多少 / 是否触顶 / 树有没有回收」）。消费链：
            # `_native_shaped` 归一化 → `_SHELL_FACT_FLAG_KEYS` → run_steps。
            **disk_guard.facts_flag(_disk_facts),
        }

    # ── 长驻命令（dev server / unbounded job） ──────────────
    async def run_long_running(
        self, token, command: str | None = None, cwd: str = ".", env: dict | None = None, *,
        argv: list[str] | None = None, log_path: str | None = None,
    ) -> "LongRunningJob":
        loop = asyncio.get_running_loop()
        spawned = await asyncio.to_thread(
            _spawn_sync, token, command, cwd, env,
            **({"argv": argv} if argv is not None else {}),
        )
        # P2-9①：log_path 非空 ⇒ stdout/stderr 滚动落盘到该路径
        job = LongRunningJob(spawned, loop, log_path=log_path)
        with _ACTIVE_LOCK:
            _ACTIVE.append(job)
        _ensure_watcher()
        return job


# 长驻命令输出缓冲上限（§5.4：滚动保留尾部，防 dev server 持续输出撑爆内存；
# 磁盘侧由下方 P2-9① 的滚动落盘承接——此「先以内存上限兜底」的旧注已过期）
_LONG_RUNNING_MAX_BUF = 512 * 1024

# P2-9①（TEST_DSH_70 批3）：长驻 job 的 stdout/stderr **滚动落盘**上限。
# 此前落盘只差最后一步：内存滚动缓冲有了（output() 却零调用方 —— grep 实锤
# 0 caller），受限 dev server 的输出全在内存里、磁盘 0 字节 ⇒ 「零输出」与
# 「健康」不可区分（原生路径有 dev-server-<port>.log，受限路径没有）。
# 轮转沿用仓库日志纪律：**截断不改名**（超限就地 truncate + 轮转标记）。
_LONG_RUNNING_LOG_MAX_BYTES = 1 * 1024 * 1024
_LOG_ROTATE_MARKER = b"\n[hiveweave] dev-server log rotated (size cap reached)\n"


class LongRunningJob:
    """单个全局 watcher 线程轮询的活跃 job（零有界池占用）。"""

    def __init__(
        self,
        spawned: _Spawned,
        loop: asyncio.AbstractEventLoop,
        *,
        log_path: str | None = None,
    ):
        self._spawned = spawned
        self._loop = loop
        self._done = asyncio.Event()
        self._out: list[bytes] = []
        self._err: list[bytes] = []
        self._out_size = 0
        self._err_size = 0
        self._finished = False
        # P2-9①：滚动落盘接收端。None = 不落盘（兼容既有调用方，行为不变）。
        # 只由 watcher 线程（drain → _log_append）单线程写，无锁。
        self._log_path = log_path
        self._log_file: IO[bytes] | None = None
        self._log_bytes = 0

    @property
    def log_path(self) -> str | None:
        """本 job 的滚动日志路径（未配置落盘时 None）。"""
        return self._log_path

    def _log_append(self, data: bytes) -> None:
        """把新排空字节追加进滚动日志（best-effort，失败放弃不影响缓冲）。

        轮转**先于写入**（本轮数据不被截断丢掉），超限就地截断重开
        （轮转截断不改名），写入轮转标记后继续。
        """
        if not data or not self._log_path:
            return
        try:
            if self._log_file is None:
                self._log_file = open(self._log_path, "ab")  # noqa: SIM115
            if (
                self._log_bytes > 0
                and self._log_bytes + len(data) > _LONG_RUNNING_LOG_MAX_BYTES
            ):
                self._log_file.close()
                # 轮转 = 截断不改名（仓库日志纪律）
                self._log_file = open(self._log_path, "wb")  # noqa: SIM115
                self._log_file.write(_LOG_ROTATE_MARKER)
                self._log_file.flush()
                self._log_bytes = len(_LOG_ROTATE_MARKER)
            self._log_file.write(data)
            self._log_file.flush()
            self._log_bytes += len(data)
        except OSError:
            # 磁盘满/句柄失效等：放弃落盘（内存缓冲仍在），不再反复尝试
            self._log_close()

    def _log_close(self) -> None:
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception as e:  # noqa: BLE001 —— 句柄已失效时关闭无从补救，留痕供轮转异常排查
                _log.debug("dev_server_log_close_failed", error=str(e))
            self._log_file = None

    @property
    def pid(self) -> int | None:
        """受限子进程的 OS pid（dev server 注册/杀进程用）。"""
        return self._spawned.pid

    def _append(self, buf: list[bytes], size: int, data: bytes) -> int:
        if data:
            buf.append(data)
            size += len(data)
            # 超限时丢弃最旧块，保尾部
            while size > _LONG_RUNNING_MAX_BUF and len(buf) > 1:
                size -= len(buf.pop(0))
            return size
        return size

    def is_exited(self) -> bool:
        try:
            rc = win32event.WaitForSingleObject(self._spawned.h_proc, 0)
            return rc == win32event.WAIT_OBJECT_0
        except pywintypes.error:
            return True

    def drain(self) -> None:
        chunks_out: list[bytes] = []
        chunks_err: list[bytes] = []
        _drain_pipe(self._spawned.out_r, chunks_out)
        _drain_pipe(self._spawned.err_r, chunks_err)
        for data in chunks_out:
            self._out_size = self._append(self._out, self._out_size, data)
        for data in chunks_err:
            self._err_size = self._append(self._err, self._err_size, data)
        # P2-9①：同批新字节滚动落盘（零输出 ⇒ 与健康可区分）
        self._log_append(b"".join(chunks_out))
        self._log_append(b"".join(chunks_err))

    def finalize(self) -> None:
        """watcher 线程调用：最后排空一次 + 通知等待方（线程安全）。"""
        self.drain()
        if self._finished:
            return
        self._finished = True
        # 进程已退出、无后续 drain ⇒ 滚动日志在此收口（close 幂等）
        self._log_close()
        try:
            self._loop.call_soon_threadsafe(self._done.set)
        except RuntimeError:
            pass

    async def wait(self, timeout_s: float | None = None) -> bool:
        if timeout_s is not None:
            try:
                await asyncio.wait_for(self._done.wait(), timeout=timeout_s)
            except asyncio.TimeoutError:
                return False
        else:
            await self._done.wait()
        return True

    def terminate(self) -> None:
        try:
            win32job.TerminateJobObject(self._spawned.job, 1)
        except pywintypes.error:
            pass

    def close(self) -> None:
        self._log_close()
        self._spawned.close()

    def output(self) -> str:
        # P6-a(TEST_DSH_62)：同 run() —— ANSI 回退解码，保住可读报错
        return decode_subprocess_output(b"".join(self._out))

    def error_output(self) -> str:
        return decode_subprocess_output(b"".join(self._err))

    @property
    def exit_code(self) -> int | None:
        """真实退出码，三态：运行中 ⇒ ``None``；已退出 ⇒ 真值；不可得 ⇒ ``None``。

        批E#3（审计 P0：``_ConfinedDevProc`` 缺 ``returncode`` ⇒ ×38
        AttributeError 的修法落点）：退出码是**独立事实**，与存活位正交 ——
        DSH ``docs/defensive-patterns.md``「Report orthogonal outcomes
        independently」：``Surface each independent fact (timedOut, signal,
        exitCode) on its own; never nest one flag's report inside another's
        branch, or a caller reads a cut-short run as a clean success.``

        判据与前台路径同源（``ConfinedRunner._run_foreground_sync`` 的
        ``GetExitCodeProcess``）。旧实现以 ``_finished``（watcher 0.25s tick
        的 finalize）为闸 —— 进程已退出但 tick 未到的窗口内会把"已退出"
        谎报成 ``None``；现改以 ``is_exited()``（WaitForSingleObject 直查）
        为闸，退出即刻可读。**绝不伪造 0**（假成功）；句柄异常 /
        ``STILL_ACTIVE``（状态位与退出码位矛盾）⇒ 如实回 ``None``（未知）。
        """
        try:
            if not self.is_exited():
                return None
            code = win32process.GetExitCodeProcess(self._spawned.h_proc)
        except Exception:  # noqa: BLE001 — 句柄失效等 ⇒ 退出码不可知
            return None
        if code == _STILL_ACTIVE:
            # 已退出却仍报 STILL_ACTIVE（259）：Windows 句柄语义的矛盾态，
            # 真实退出码 259 与它不可区分 ⇒ 按未知处理，不谎报。
            return None
        return int(code)


_ACTIVE: list[LongRunningJob] = []
_ACTIVE_LOCK = threading.Lock()
_WATCHER_STOP = threading.Event()
_watcher_thread: threading.Thread | None = None
_watcher_started_lock = threading.Lock()


def _ensure_watcher() -> None:
    global _watcher_thread
    with _watcher_started_lock:
        if _watcher_thread is not None and _watcher_thread.is_alive():
            return
        _WATCHER_STOP.clear()
        _watcher_thread = threading.Thread(
            target=_watcher_loop, name="acl-watcher", daemon=True)
        _watcher_thread.start()


def _watcher_loop() -> None:
    while not _WATCHER_STOP.is_set():
        _WATCHER_STOP.wait(0.25)
        if _WATCHER_STOP.is_set():
            break
        done: list[LongRunningJob] = []
        with _ACTIVE_LOCK:
            for job in list(_ACTIVE):
                job.drain()
                if job.is_exited():
                    job.finalize()
                    done.append(job)
            for job in done:
                _ACTIVE.remove(job)


def stop_watcher() -> None:
    """测试/后端退出时调用：停 watcher 并关闭活跃 job（Job 语义全灭）。

    join 旧线程并复位引用 —— 否则 stop 后 ~250ms 内有新 long-running job
    注册时，_ensure_watcher 见旧线程仍 alive 而不起新线程 → 新 job 无人轮询。
    """
    global _watcher_thread
    _WATCHER_STOP.set()
    with _ACTIVE_LOCK:
        jobs = list(_ACTIVE)
        _ACTIVE.clear()
    for job in jobs:
        job.terminate()
        job.finalize()
        job.close()
    with _watcher_started_lock:
        t = _watcher_thread
        _watcher_thread = None
    if t is not None:
        t.join(timeout=2.0)  # daemon 线程 0.25s 节拍，join 很快返回
