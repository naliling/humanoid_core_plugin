"""把测试用的临时目录钉在「系统临时目录」上，绝不在仓库里堆 tmp* 目录。

排查结论（本机实测，别凭印象改）：

1. 测试里没有任何一处 `mkdtemp(dir=...)` 指向仓库——临时目录建在仓库根，根因在
   `tempfile` 自己：`_candidate_tempdir_list()` 的**最后一位永远是 `os.getcwd()`**，
   当前面所有候选都写不了时，它就退到工作目录，于是 `tmpXXXXXXXX` 全堆在仓库根。
2. 本机系统临时目录（`C:\\Users\\<user>\\AppData\\Local\\Temp`）在受限环境里
   `os.open(O_CREAT|O_EXCL)` 直接 PermissionError 13，CPython 探完一圈就回退到 cwd
   （`tempfile.gettempdir()` 实测返回仓库目录）。
3. 所以这里只做一件事：选定一个**真的能写**、且**在仓库之外**的目录，写进
   `tempfile.tempdir`。优先系统临时目录（环境变量 → 平台默认位置），一个都写不了
   才退到仓库**之外**的工作区目录 `<workspace>/misc/_test_tmp`（进程退出时整个删掉）。
   无论哪条路径，仓库里都不会再冒出 tmp*。

只在测试进程里生效：插件运行时不用它，线上临时文件照旧走系统临时目录。
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path
from typing import List, Optional

#: 插件仓库根（tests/ 的上一级）。
_REPO_ROOT = Path(__file__).resolve().parent.parent
#: 仓库之外的兜底位置：系统临时目录全不可写时才用，退出时整个删掉。
_FALLBACK = _REPO_ROOT.parent.parent / "misc" / "_test_tmp"

_ENV_KEYS = ("TMPDIR", "TEMP", "TMP")

_pinned: Optional[str] = None
_probe_seq = 0


def _inside_repo(path: Path) -> bool:
    """仓库里的目录绝不当临时目录——这正是这次要修掉的那件事。"""
    try:
        path.resolve().relative_to(_REPO_ROOT.resolve())
        return True
    except (OSError, ValueError):
        return False


def _platform_defaults() -> List[str]:
    """平台默认临时目录。Windows 上是 <LOCALAPPDATA>\\Temp，POSIX 上是 /tmp。"""
    out: List[str] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        out.append(os.path.join(local, "Temp"))
    profile = os.environ.get("USERPROFILE")
    if profile:
        out.append(os.path.join(profile, "AppData", "Local", "Temp"))
    out.append("/tmp")
    out.append("/var/tmp")
    return out


def _candidates() -> List[str]:
    out: List[str] = []
    for key in _ENV_KEYS:
        value = os.environ.get(key)
        if value:
            out.append(value)
    out.extend(_platform_defaults())
    return out


def _writable(path: str, *, create: bool = False) -> bool:
    """真建一个探针文件来判断能不能写。

    故意不用 `tempfile.mkstemp`：本机受限环境里 `mkstemp(dir=<被拦目录>)` 会卡住
    （实测几十秒不返回），而裸 `os.open(O_CREAT|O_EXCL)` 立刻抛 PermissionError。
    也故意默认不建目录：探 `C:\\temp` 这类路径不能顺手在用户盘根上造目录。
    """
    global _probe_seq
    try:
        if create:
            os.makedirs(path, exist_ok=True)
        elif not os.path.isdir(path):
            return False
        _probe_seq += 1
        probe = os.path.join(path, ".hc-probe-%d-%d" % (os.getpid(), _probe_seq))
        fd = os.open(probe, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        os.close(fd)
        os.unlink(probe)
        return True
    except OSError:
        return False


def _system_default() -> Optional[str]:
    """问 CPython 自己要默认临时目录；拿不到（或拿到仓库里）就当没有。"""
    getter = getattr(tempfile, "_get_default_tempdir", None)
    if getter is None:
        return None
    try:
        found = getter()
    except Exception:  # noqa: BLE001 - 私有 API，任何异常都按「没有」处理
        return None
    if not found or _inside_repo(Path(found)):
        return None
    return found


def resolve() -> str:
    """挑出本进程该用的临时目录（探针只跑一次，结果由 pin() 缓存）。"""
    found = _system_default()
    if found is not None:
        return found
    for raw in _candidates():
        try:
            path = Path(raw)
        except (OSError, ValueError):
            continue
        if _inside_repo(path):
            continue
        if _writable(str(path)):
            return str(path)
    # 系统临时目录一个都写不了：退到仓库之外的工作区目录，退出时清掉。
    # 按进程隔离：两个仓库的测试并发跑时会共用同一个兜底目录，先退出的进程把目录
    # 整个删掉，另一个进程随后的 mkdtemp 全部 FileNotFoundError（实测一整轮 1012 条
    # 全是这个原因）。各自用 pid 子目录，互不牵连。
    fallback = _FALLBACK / f"pid{os.getpid()}"
    _writable(str(fallback), create=True)
    atexit.register(shutil.rmtree, str(fallback), True)
    return str(fallback)


def pin() -> str:
    """把 `tempfile.tempdir` 钉住并返回它；重复调用只算第一次。"""
    global _pinned
    if _pinned is None:
        _pinned = resolve()
        tempfile.tempdir = _pinned
    return _pinned


def pinned() -> Optional[str]:
    """已经钉住的目录；还没钉就是 None（给断言用）。"""
    return _pinned
