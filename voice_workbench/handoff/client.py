"""目标机：按主电脑给的清单接收文件，再把写死的路径改成本机的。

接收本身不难，难的是「过来之后还能跑」。三类东西里含有主电脑的绝对路径：
venv 的 pyvenv.cfg、config.json（含批量后端设置）、数据库里的声音快照。
漏掉任何一类，界面看起来正常，直到按下生成才报错——所以在接收结束时
就一次性全部改写，并把结果写进回执。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .protocol import APPROVED, CHECKING, DENIED, EXPIRED, TRANSFERRING, VERIFYING, file_key

CHUNK = 1024 * 1024
# 一份清单是 4.8 万个文件（scipy/linalg 这种目录里全是几十 KB 的小文件）。
# 每个文件都重新握手、都写 .part + 凭证 + 改名，单文件成本就变成 8 毫秒，
# 光小文件就要十几分钟。所以：小于这个尺寸的直写目标、边下边算校验值。
DIRECT_WRITE = 4 * 1024 * 1024
# 并行几路去取。瓶颈是小文件的文件系统往返（建文件、写、改名、Defender 扫描），
# 4 路足以把等待叠起来；再多收益递减还会打满机械盘。
DEFAULT_WORKERS = 4
STREAM = 256 * 1024
REPORT_INTERVAL = 0.15
USER_AGENT = "ShengjianHandoff/2"


class HandoffError(RuntimeError):
    """带错误码的失败：界面据此决定「重试 / 停止 / 换地址」，而不是解析中文。"""

    def __init__(self, message, code=""):
        super().__init__(message)
        self.code = code


def _opener(ssl_context=None):
    # A system proxy would make two machines on the same LAN fail to see each other.
    handlers = [urllib.request.ProxyHandler({})]
    if ssl_context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
    return urllib.request.build_opener(*handlers)


def _get(url, headers=None, timeout=30, ssl_context=None):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    return _opener(ssl_context).open(request, timeout=timeout)


class _Connection:
    """一条可复用的连接。

    一次接收要取几万个文件，原来每个文件都新建一次连接：握手、服务端起线程、
    TEARDOWN，单是这一项就占掉小文件近三成时间。HTTP/1.1 的 keep-alive 本来
    就能省掉它，只要别每次都换连接。

    对端空闲超时会静默关掉连接，这时 `getresponse` 抛 `RemoteDisconnected`
    ——那是 keep-alive 的正常结局，重开一条再发一次即可（GET 没有请求体，重发安全）。
    """

    def __init__(self, host, port, timeout=60, scheme="http", ssl_context=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.scheme = "https" if scheme == "https" else "http"
        self.ssl_context = ssl_context
        self.handle = None

    def get(self, path, headers=None):
        for attempt in (1, 2):
            try:
                if self.handle is None:
                    factory = (http.client.HTTPSConnection if self.scheme == "https"
                               else http.client.HTTPConnection)
                    if self.scheme == "https":
                        self.handle = factory(self.host, self.port, timeout=self.timeout,
                                              context=self.ssl_context)
                    else:
                        self.handle = factory(self.host, self.port, timeout=self.timeout)
                self.handle.request("GET", path, headers={"User-Agent": USER_AGENT, **(headers or {})})
                return self.handle.getresponse()
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def close(self):
        if self.handle is not None:
            try:
                self.handle.close()
            except OSError:
                pass
            self.handle = None


def _sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def fetch_manifest(base: str, ssl_context=None):
    try:
        with _get(base.rstrip("/") + "/manifest.json", {"Accept-Encoding": "gzip"},
                  ssl_context=ssl_context) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            value = json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise HandoffError("配对码不正确，或主电脑已结束分发。", "HANDOFF_BAD_CODE") from exc
        if exc.code == 410:
            raise HandoffError("这次交接已经在主电脑上结束，请重新开始接收。", "HANDOFF_EXPIRED") from exc
        raise HandoffError(f"主电脑返回 {exc.code}：{exc.reason}", "HANDOFF_FAILED") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise HandoffError(f"连不上主电脑：{exc}", "HANDOFF_UNREACHABLE") from exc
    if not isinstance(value.get("entries"), list):
        raise HandoffError("清单格式无法识别，请更新主电脑上的声笺。", "HANDOFF_VERSION")
    return value


def plan(entries, target_data: Path, target_install: Path, rewritten=None):
    """Split the manifest into what is missing and what is already correct.

    ``rewritten`` holds hashes of files this machine intentionally changed after
    receiving them (rebased paths). Without it every re-sync would re-send the
    whole library database, because its digest no longer matches the source.
    """
    rewritten = rewritten or {}
    missing, present = [], []
    for entry in entries:
        root = target_install if entry["target"] == "install" else target_data
        path = root / entry["rel"]
        # A rebased file has a different size by definition, so the cheap size
        # gate must be skipped for it — otherwise every re-sync re-downloads it.
        expected_local = rewritten.get(entry["id"])
        # 被占用而停在 .incoming 的内容也算「已经有了」：下次启动就会换上，
        # 不认它的话，没关程序的那次重灌会把同一个库再传一遍。
        found = False
        for candidate in (path, path.with_name(path.name + ".incoming")):
            if not candidate.is_file() or not (expected_local or candidate.stat().st_size == entry["size"]):
                continue
            actual = _sha256(candidate)
            if actual and (actual == entry.get("sha256") or actual == expected_local):
                found = True
                break
        (present if found else missing).append(entry)
    return missing, present


def _receipt_path(data_dir) -> Path:
    return Path(data_dir) / "handoff" / "receipt.json"


def _rewritten_hashes(data_dir) -> dict:
    try:
        value = json.loads(_receipt_path(data_dir).read_text(encoding="utf-8"))
        recorded = value.get("rewritten")
        return recorded if isinstance(recorded, dict) else {}
    except (OSError, ValueError):
        return {}


def _record_rewritten(data_dir, manifest) -> dict:
    """Remember the post-rebase digest of everything relocation touched."""
    data_dir = Path(data_dir)
    recorded = {}
    for entry in manifest.get("entries", []):
        if entry["rel"] in ("config.json", "tasks.sqlite3") or entry["rel"].endswith("pyvenv.cfg"):
            # 记「最终会生效的那份」的摘要：被占用时内容停在 .incoming，
            # 换上之后字节不变，摘要仍然对得上，重灌才不会白传一遍。
            path = _live(data_dir / entry["rel"])
            if path.is_file():
                recorded[entry["id"]] = _sha256(path)
    return recorded


class Receiver:
    def __init__(self, base: str, data_dir, install_dir, log=None, progress=None,
                 overall=None, cancelled=None, workers=DEFAULT_WORKERS, ssl_context=None):
        self.base = base.rstrip("/")
        parts = urlsplit(self.base)
        self.host, self.port = parts.hostname or "127.0.0.1", parts.port or (443 if parts.scheme == "https" else 80)
        self.scheme = "https" if parts.scheme == "https" else "http"
        self.ssl_context = ssl_context
        # base 里带着配对码，取文件时它就是这个前缀。
        self.prefix = parts.path.strip("/")
        self.data_dir = Path(data_dir)
        self.install_dir = Path(install_dir)
        self.log = log or (lambda text: None)
        self.progress = progress or (lambda done, total, name: None)
        # 整体进度用于「已传 3.2 / 9.7 GB」这种显示；progress 只描述当前文件。
        self.overall = overall or (lambda done, total, name: None)
        self.cancelled = cancelled
        self.workers = max(1, int(workers))
        self.lock = threading.Lock()
        self.completed = 0
        self.total_size = 0
        self.files_total = 0
        self.files_done = 0
        # 目标文件被本机正在运行的程序占着（典型是 tasks.sqlite3）时，
        # 收下来的内容先停在 .incoming，等下一次启动再由主程序换上。
        self.parked = []
        self.stopped = False
        self._bytes_done = 0
        self._last_report = 0.0
        self._fatal = None

    def _advance(self, count, size, name):
        """收到一块内容：先记账，再按节流频率喂给界面。

        并行之后 `completed + 本文件偏移` 这种算法会串账（别人的文件也在涨），
        所以进度只认一个全局累加量，谁收到谁往里加。
        """
        with self.lock:
            self._bytes_done += count
            done = self._bytes_done
        now = time.monotonic()
        if now - self._last_report < REPORT_INTERVAL:
            return
        self._last_report = now
        self.progress(done, self.total_size or size, name)
        self.overall(done, self.total_size or size, name)

    def _credential(self, partial: Path) -> Path:
        return partial.with_name(partial.name + ".json")

    def _load_credential(self, partial: Path, entry) -> str:
        """断点凭证：这份 .part 到底属于清单里的哪个文件、期望多大、校验值多少。

        只有长度是不够的——清单换了、文件在主端更新了，长度凑巧相同就会把两份
        内容接在一起。凭证对不上就当没有断点。
        """
        try:
            value = json.loads(self._credential(partial).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if value.get("file_key") != file_key(entry["id"]):
            return ""
        if value.get("size") != entry["size"] or value.get("sha256") != entry.get("sha256"):
            return ""
        return str(value.get("sha256") or "")

    def _save_credential(self, partial: Path, entry):
        try:
            self._credential(partial).write_text(json.dumps({
                "file_key": file_key(entry["id"]), "size": entry["size"],
                "sha256": entry.get("sha256", ""), "updated": time.time()},
                ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _drop_partial(self, partial: Path):
        partial.unlink(missing_ok=True)
        self._credential(partial).unlink(missing_ok=True)

    def _settle(self, partial: Path, target: Path, entry, digest="") -> bool:
        """把收完的 .part 变成正式文件；目标被占用时退到旁路，不丢进度。

        ``digest`` 是边下边算出来的 sha256：给了就不再回头把文件读一遍。
        """
        expected = entry.get("sha256") or ""
        if expected and (digest or _sha256(partial)) != expected:
            self._drop_partial(partial)
            self.log(f"校验不一致，重新接收 {entry['rel']}")
            return False
        try:
            os.replace(partial, target)
            self._credential(partial).unlink(missing_ok=True)
            return True
        except PermissionError:
            pass
        parked = target.with_name(target.name + ".incoming")
        try:
            os.replace(partial, parked)
        except OSError:
            # 连旁路都写不进去：留着 .part，下次从断点继续。
            self.log(f"{entry['rel']} 正被占用，进度已保留，关闭声笺后再接收即可。")
            return True
        self._credential(partial).unlink(missing_ok=True)
        self.parked.append(entry["rel"])
        self.log(f"{entry['rel']} 正被占用，已收为 {parked.name}，下次启动声笺时自动换上。")
        return True

    def _target(self, entry) -> Path:
        root = self.install_dir if entry["target"] == "install" else self.data_dir
        return root / entry["rel"]

    def download(self, entry, index, protocol=2, connection=None):
        """取一个文件；返回 False 表示它在主电脑上已经过期，跳过即可。"""
        owned = connection is None
        connection = connection or _Connection(self.host, self.port, scheme=self.scheme,
                                               ssl_context=self.ssl_context)
        try:
            return self._download_with(connection, entry, index, protocol)
        finally:
            if owned:
                connection.close()

    def _stream_to(self, response, path: Path, mode, offset, size, entry, keep_digest=True):
        """边写边算，顺手报进度。返回 (digest, 写完的偏移)。"""
        hasher = hashlib.sha256() if keep_digest else None
        with path.open(mode) as out:
            while True:
                block = response.read(STREAM)
                if not block:
                    break
                out.write(block)
                if hasher is not None:
                    hasher.update(block)
                offset += len(block)
                self._advance(len(block), size, entry["rel"])
        return (hasher.hexdigest() if hasher is not None else ""), offset

    def _download_with(self, connection, entry, index, protocol):
        target = self._target(entry)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        size = entry["size"]
        expected = entry.get("sha256") or ""
        if partial.is_file():
            credential = self._load_credential(partial, entry)
            # 没有凭证（0.10 留下的 .part）但长度正好等于清单里的尺寸时先留着：
            # 下一次 settle 会按 sha256 复核，对得上就说明上次只是改名没成功。
            # 长度对不上的无凭证断点没有意义，直接丢掉。
            if not credential and partial.stat().st_size != size:
                self._drop_partial(partial)
        path = (f"/{self.prefix}/file/{file_key(entry['id'])}" if protocol >= 2
                else f"/{self.prefix}/file/{index}")
        for attempt in (1, 2):
            # 小文件直写目标：省掉建 .part、写凭证、改名三步。断点对 2 KB 没有
            # 意义，而这三步在 Windows 上要过一遍 Defender，比传输本身还贵。
            direct = size <= DIRECT_WRITE and not partial.is_file()
            offset = 0 if direct else (partial.stat().st_size if partial.is_file() else 0)
            if offset > size:
                self._drop_partial(partial)
                offset = 0
            if offset and offset == size:
                # 上一次已经收完，只是最后一步改名没成功（目标被占用）。
                # 这时再发 Range: bytes=<size>- 服务端只能回 416，所以先就地收尾。
                if self._settle(partial, target, entry):
                    return True
                offset = 0
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            try:
                response = connection.get(path, headers)
            except (http.client.HTTPException, OSError) as exc:
                if attempt == 2:
                    raise HandoffError(f"{entry['rel']} 下载中断：{exc}", "HANDOFF_TRANSFER") from exc
                self.log(f"重试 {entry['rel']}（{exc}）")
                time.sleep(0.5)
                continue
            digest = ""
            try:
                status = response.status
                if status == 404 and protocol >= 2 and attempt == 1:
                    # 主端是 0.10.x：只认下标寻址。退回去再试一次。
                    response.read()
                    path = f"/{self.prefix}/file/{index}"
                    continue
                if status == 404:
                    # 主电脑上的临时文件已经过期；少它一个不影响整体。
                    response.read()
                    self._drop_partial(partial)
                    self.log(f"文件已在主电脑上过期，跳过：{entry['rel']}")
                    return False
                if status == 416:
                    # 断点位置越界：主电脑那份比我们以为的短，从头再来。
                    response.read()
                    self._drop_partial(partial)
                    if attempt == 2:
                        raise HandoffError(f"{entry['rel']} 断点位置无效，请重新开始交接。")
                    self.log(f"重新接收 {entry['rel']}（断点位置无效）")
                    continue
                if status not in (200, 206):
                    response.read()
                    if attempt == 2:
                        raise HandoffError(f"{entry['rel']} 下载失败：HTTP {status}")
                    self.log(f"重试 {entry['rel']}（HTTP {status}）")
                    time.sleep(0.5)
                    continue
                if status == 200 and offset:
                    # 服务端没认 Range，整份重来；继续 append 会把两份接在一起。
                    offset = 0
                if direct:
                    try:
                        digest, offset = self._stream_to(response, target, "wb", 0, size, entry)
                    except PermissionError:
                        # 目标正被别的程序占着：退回 .part，收完落到 .incoming。
                        direct = False
                        self._save_credential(partial, entry)
                        digest, offset = self._stream_to(response, partial, "wb", 0, size, entry)
                elif offset:
                    # 接着上次的字节写，校验值只能回头整份复核（断点很少走到这里）。
                    self._save_credential(partial, entry)
                    digest, offset = self._stream_to(response, partial, "ab", offset, size, entry,
                                                     keep_digest=False)
                else:
                    self._save_credential(partial, entry)
                    digest, offset = self._stream_to(response, partial, "wb", 0, size, entry)
            except (http.client.HTTPException, OSError) as exc:
                if direct:
                    # 直写的目标现在只有半份内容，留着会被下次 plan 当成「已存在」。
                    target.unlink(missing_ok=True)
                if attempt == 2:
                    raise HandoffError(f"{entry['rel']} 下载中断：{exc}", "HANDOFF_TRANSFER") from exc
                self.log(f"重试 {entry['rel']}（{exc}）")
                time.sleep(0.5)
                continue
            finally:
                response.close()
            if direct:
                if offset != size or (expected and digest != expected):
                    target.unlink(missing_ok=True)
                    if attempt == 2:
                        raise HandoffError(f"{entry['rel']} 校验失败，请重新开始交接。")
                    self.log(f"重新接收 {entry['rel']}（校验不一致）")
                    continue
                return True
            if self._settle(partial, target, entry, digest):
                return True
        raise HandoffError(f"{entry['rel']} 校验失败，请重新开始交接。")

    def run(self, manifest, resume=True, protocol=2, on_file=None, on_plan=None):
        entries = manifest["entries"]
        if resume:
            missing, present = plan(entries, self.data_dir, self.install_dir, _rewritten_hashes(self.data_dir))
        else:
            missing, present = list(entries), []
        index_of = {id(entry): position for position, entry in enumerate(entries)}
        total = sum(entry["size"] for entry in missing)
        self.total_size, self.completed = total, 0
        self._bytes_done, self._fatal = 0, None
        self.files_total, self.files_done = len(missing), 0
        self.log(f"需要接收 {len(missing)} 个文件 / {total / 1024 ** 3:.1f} GB，已存在 {len(present)} 个。")
        # plan() 要把每个已存在文件整份读一遍算 sha256，这段时间一点字节都不会
        # 往目标目录里落。让调用方在这里切出「正在接收」，否则界面会挂着一个
        # 不动的 0%，看起来跟卡死没有区别。
        if on_plan is not None:
            on_plan(len(missing), len(present))
        skipped_expired = 0
        if not missing:
            return {"downloaded": 0, "skipped": len(present), "expired": 0, "bytes": total,
                    "parked": [], "stopped": False, "files_total": 0, "files_done": 0}

        jobs: queue.Queue = queue.Queue()
        for entry in missing:
            jobs.put((entry, index_of[id(entry)]))
        # 一次拿几万个文件时，真正的瓶颈是每个文件的文件系统往返与握手延迟；
        # 并行几路把等待叠起来就行，不必开到 16 路把机械盘打乱。
        lanes = max(1, min(self.workers, len(missing)))

        def lane():
            nonlocal skipped_expired
            connection = _Connection(self.host, self.port, scheme=self.scheme,
                                     ssl_context=self.ssl_context)
            try:
                while self._fatal is None and not (self.cancelled is not None and self.cancelled.is_set()):
                    try:
                        entry, position = jobs.get_nowait()
                    except queue.Empty:
                        return
                    self.overall(self._bytes_done, total, entry["rel"])
                    try:
                        done = self.download(entry, position, protocol, connection)
                    except HandoffError as exc:
                        self._fatal = exc
                        return
                    except (OSError, http.client.HTTPException) as exc:
                        self._fatal = HandoffError(f"{entry['rel']} 下载中断：{exc}", "HANDOFF_TRANSFER")
                        return
                    if not done:
                        with self.lock:
                            skipped_expired += 1
                        continue
                    with self.lock:
                        self.files_done += 1
                        self.completed += entry["size"]
                        finished = self.files_done
                    if on_file is not None:
                        on_file(finished, self.files_total, entry["rel"])
                    self.log(f"[{finished / max(self.files_total, 1) * 100:5.1f}%] {entry['rel']}")
            finally:
                connection.close()

        threads = [threading.Thread(target=lane, name=f"handoff-lane-{index + 1}", daemon=True)
                   for index in range(lanes)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if self.cancelled is not None and self.cancelled.is_set():
            self.stopped = True
            self.log("已停止。已收下的内容都保留着，下次从断点继续。")
        if self._fatal is not None and not self.stopped:
            raise self._fatal
        with self.lock:
            downloaded = self.files_done
        return {"downloaded": downloaded, "skipped": len(present),
                "expired": skipped_expired, "bytes": total, "parked": list(self.parked),
                "stopped": self.stopped,
                "files_total": self.files_total, "files_done": self.files_done}


# -- 路径改写 -------------------------------------------------------------

def _live(path: Path) -> Path:
    """被占用而停在 .incoming 的那一份才是本次收到的新内容。"""
    parked = path.with_name(path.name + ".incoming")
    return parked if parked.is_file() else path


def _swap(text: str, before: str, after: str) -> str:
    if not before:
        return text
    return re.sub(re.escape(before), lambda _: after, text, flags=re.IGNORECASE)


def rewrite_venvs(data_dir: Path, source: str):
    """Point every managed venv at the interpreter that travelled with it."""
    data_dir = Path(data_dir)
    changed = []
    candidates = sorted(data_dir.glob("runtime/qwen-batch/env-*/pyvenv.cfg"))
    candidates += sorted(data_dir.glob("runtime/qwen-batch/env-*/pyvenv.cfg.incoming"))
    for config in candidates:
        try:
            text = config.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # pyvenv.cfg records Windows paths with backslashes; rebase both spellings.
        updated = _swap(_swap(text, source, str(data_dir)), source.replace("\\", "/"), str(data_dir).replace("\\", "/"))
        if updated != text:
            config.write_text(updated, encoding="utf-8")
            changed.append(str(config))
    return changed


def _merge_voice_shelves(new: dict, old: dict) -> bool:
    """Keep voices that only exist on this machine.

    A batch handover ships the master's config.json; replacing the slave's file
    would erase every preset the slave made locally. Same-id entries still take
    the master's version (that is what makes a handed-over voice playable here).
    """
    changed = False
    for key in ("voices", "model_templates"):
        incoming = new.get(key)
        local = old.get(key)
        if not isinstance(incoming, list):
            if isinstance(local, list):
                new[key] = local
                changed = True
            continue
        known = {str(item.get("id") or "") for item in incoming if isinstance(item, dict)}
        extra = [item for item in (local or [])
                 if isinstance(item, dict) and str(item.get("id") or "") not in known]
        if extra:
            new[key] = incoming + extra
            changed = True
    deleted = old.get("deleted_voices")
    if isinstance(deleted, dict):
        merged = dict(deleted)
        merged.update(new.get("deleted_voices") or {})
        if merged != (new.get("deleted_voices") or {}):
            new["deleted_voices"] = merged
            changed = True
    return changed


def rewrite_config(data_dir: Path, source: str):
    from ..config import atomic_json
    from ..data_paths import _rebase_config

    data_dir = Path(data_dir)
    path = _live(data_dir / "config.json")
    if not path.is_file() or not source:
        return False
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    old_path = data_dir / "config.json"
    old = {}
    if path != old_path and old_path.is_file():
        try:
            old = json.loads(old_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
    merged = _merge_voice_shelves(value, old)
    updated = _rebase_config(value, Path(source), data_dir)
    if updated != value or merged:
        atomic_json(path, updated)
        return True
    return False


def _batch_model_dir(data_dir: Path):
    """The HF weight directory the batch backend will actually load.

    候选顺序有讲究：先认 config 指向的那一份；它不在了，**只在同名尺寸目录里**
    找（配置说 1.7B 就仍在 1.7B 里找）；最后才全量兜底。

    中间这一步不能省。少了它，配置指向 1.7B 而目录名对不上时，会按字典序
    掉到 0.6B——从机上「声音变了」，而界面还写着「已就位」。这跟
    `DISPATCH_VOICE_MISMATCH` 宁可报错也不换声音是同一条原则。
    """
    try:
        value = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = {}
    root = Path(str((value.get("batch_inference") or {}).get("model_dir") or ""))
    sizes = sorted(p for p in (data_dir / "models" / "qwen-batch").glob("*/*") if p.is_dir())
    if root:
        # 配置说了尺寸，就只在这个尺寸里找。找不到返回 None——上层据此不动
        # 预设，批量后端会明说「模型不可用」，而不是拿另一份权重出声。
        candidates = [root]
        if root.parent.name:
            candidates += [p for p in sizes if p.parent.name.casefold() == root.parent.name.casefold()]
    else:
        # 配置为空是另一回事：没有「用户以为的尺寸」，挑哪一份都没有背叛谁。
        candidates = sizes
    seen = set()
    for candidate in candidates:
        key = str(candidate).casefold()
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_dir() and (candidate / "config.json").is_file() and any(candidate.glob("*.safetensors")):
            return candidate
    return None


def rewrite_batch_only(data_dir: Path):
    """把纯批量交接的预设改指 HF 目录。

    批量准入要求 ``voice.model_dir`` 与 ``batch_inference.source_model`` 是同一路径；
    只带批量资产时 GGUF 与原生引擎都没过来，因此两者一起改指本地 HF 权重目录。
    GGUF 仍然存在时（全量镜像）什么都不动，原生路径保持可用。
    """
    from ..config import atomic_json

    data_dir = Path(data_dir)
    path = _live(data_dir / "config.json")
    if not path.is_file():
        return False
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    batch = value.get("batch_inference")
    if not isinstance(batch, dict):
        return False
    source = str(batch.get("source_model") or "")
    if not source or Path(source).is_file():
        return False
    model = _batch_model_dir(data_dir)
    if model is None:
        return False
    changed = False

    def retarget(voice):
        nonlocal changed
        raw = str(voice.get("model_dir") or "") if isinstance(voice, dict) else ""
        if not raw or Path(raw).suffix.lower() != ".gguf":
            return
        voice["model_dir"] = str(model)
        voice["engine_executable"] = ""
        changed = True

    for shelf in (value.get("voices") or [], value.get("model_templates") or []):
        for voice in shelf:
            retarget(voice)
    for voice in (value.get("deleted_voices") or {}).values():
        retarget(voice)
    if Path(source) != model:
        batch["source_model"] = str(model)
        changed = True
    if changed:
        atomic_json(path, value)
    return changed


def rewrite_database(data_dir: Path, source: str):
    """Rebase the voice snapshots stored inside finished jobs and segments."""
    from contextlib import closing

    from ..data_paths import _rebase_config, rebase_paths

    data_dir = Path(data_dir)
    path = _live(data_dir / "tasks.sqlite3")
    if not path.is_file() or not source:
        return 0
    rows = 0
    # closing() matters: `with conn` only commits, it never closes, and a leaked
    # handle makes the next attempt to replace this file fail with WinError 5.
    with closing(sqlite3.connect(path)) as db, db:
        for table, column in (("jobs", "voice"), ("segments", "voice"), ("segments", "provenance")):
            columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                continue
            for rowid, payload in db.execute(f"SELECT rowid,{column} FROM {table} WHERE {column} IS NOT NULL").fetchall():
                try:
                    value = json.loads(payload)
                except ValueError:
                    continue
                updated = json.dumps(_rebase_config(value, Path(source), data_dir), ensure_ascii=False)
                if updated != payload:
                    db.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?", (updated, rowid))
                    rows += 1
        if db.execute("SELECT name FROM sqlite_master WHERE name='cache'").fetchone():
            for key, value in db.execute("SELECT key,path FROM cache").fetchall():
                rebased = rebase_paths(value, Path(source), data_dir)
                if rebased != value:
                    db.execute("UPDATE cache SET path=? WHERE key=?", (rebased, key))
                    rows += 1
    return rows


def merge_local_voices(data_dir, old: dict) -> bool:
    """把接收前本机的音色/模板并回新配置；同 id 以新（主端）为准。"""
    if not old:
        return False
    from ..config import atomic_json

    path = _live(Path(data_dir) / "config.json")
    if not path.is_file():
        return False
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not _merge_voice_shelves(value, old):
        return False
    atomic_json(path, value)
    return True


def relocate(data_dir, source: str):
    """Run all rewrites and report what changed."""
    data_dir = Path(data_dir)
    config = rewrite_config(data_dir, source)
    batch_only = rewrite_batch_only(data_dir)
    return {"venv": rewrite_venvs(data_dir, source), "config": bool(config or batch_only),
            "batch_only": batch_only, "database_rows": rewrite_database(data_dir, source)}


# -- 入口 -----------------------------------------------------------------

def receive(base, data_dir, install_dir, log=None, progress=None, resume=True,
            overall=None, cancelled=None, rewrite=True, on_file=None, protocol=2, on_phase=None,
            workers=DEFAULT_WORKERS, ssl_context=None):
    receiver = Receiver(base, data_dir, install_dir, log, progress, overall, cancelled, workers,
                        ssl_context=ssl_context)
    manifest = fetch_manifest(base, ssl_context=ssl_context)
    # 接收会覆盖 config.json；先留一份本机的音色/模板，等新文件落盘后并回去。
    local_config = {}
    try:
        local_config = json.loads((Path(data_dir) / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        local_config = {}
    # 先把「核对本机已有文件」这一步单独报出去：它要读一遍全部字节，却不产生
    # 任何接收进度。混在 transferring 里会让人以为传输卡在第一秒。
    if on_phase is not None:
        on_phase(CHECKING)
    result = receiver.run(manifest, resume=resume, protocol=protocol, on_file=on_file,
                          on_plan=lambda missing, present: on_phase is not None
                          and on_phase(TRANSFERRING))
    if on_phase is not None:
        on_phase(VERIFYING)
    if rewrite:
        merge_local_voices(data_dir, local_config)
    # 同一台电脑收自己时路径本来就是对的，改写只会把本机配置改坏。
    result["relocated"] = (relocate(data_dir, manifest.get("data_dir", "")) if rewrite else
                           {"venv": [], "config": False, "batch_only": False, "database_rows": 0})
    result["manifest"] = {k: manifest.get(k) for k in ("version", "scope", "files", "bytes")}
    try:
        path = _receipt_path(data_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"result": result, "finished": time.time(),
                                    "rewritten": _record_rewritten(data_dir, manifest)},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return result


def parse_address(text):
    """把用户粘进来的一行拆成 host / port / 配对码。

    主电脑界面上显示的就是 ``http://192.168.1.5:9000/ABCD2345/``，用户最自然的
    动作是整行复制；所以这里既认整条 URL，也认 ``192.168.1.5:9000/ABCD2345``
    这种去掉协议头的写法。没写端口就返回 0，由调用方提示补上——主端的端口
    是每次随机挑的，猜不出来。
    """
    value = str(text or "").strip()
    if not value:
        return "", 0, ""
    if "://" not in value:
        value = "http://" + value
    try:
        parts = urlsplit(value)
        port = parts.port or 0
    except ValueError:
        return "", 0, ""
    code = "/".join(part for part in parts.path.split("/") if part)
    return (parts.hostname or ""), port, code


def discover_target(prefer=""):
    """同网段里找正在分发的主电脑；指定了地址就只认那一台。

    知道地址的时候也照发一份询问——主电脑是收到「who」才登记令牌的，
    不发这一下，后面点「允许」也无码可发。
    """
    from .discovery import announce

    found = [item for item in announce(unicast=prefer) if not item.get("self")]
    if prefer:
        return next((item for item in found if item["host"] == prefer), None)
    return found[0] if found else None


def request_access(host, port, token, label="", timeout=5, scheme="http", ssl_context=None):
    """通过 HTTP(S) 登记一条接入请求，返回主端当前的态度。

    以前这一步走 UDP（一问一答，丢了就只能等超时）。改成 HTTP 之后，请求在
    主端是一个有状态的对象：可以排队、可以被拒绝、可以过期，从端也能明确
    区分「还没人点」和「被拒了」。
    """
    body = json.dumps({"token": token, "label": label}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(f"{scheme}://{host}:{port}/request", data=body,
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": USER_AGENT}, method="POST")
    try:
        with _opener(ssl_context).open(request, timeout=timeout) as response:
            return json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 503:
            return {"state": "not-ready"}
        raise HandoffError(f"主电脑没有接受这次申请（HTTP {exc.code}）", "HANDOFF_REFUSED") from exc
    except (urllib.error.URLError, OSError) as exc:
        # 单独给一个码：调用方要能区分「还没起来，值得再等」和「被拒了」。
        raise HandoffError(f"连不上主电脑：{exc}", "HANDOFF_UNREACHABLE") from exc


def access_state(host, port, token, timeout=5, scheme="http", ssl_context=None):
    """查一次授权结果；批准时顺带带回配对码（只发一次）。"""
    try:
        with _get(f"{scheme}://{host}:{port}/request/{token}", timeout=timeout,
                  ssl_context=ssl_context) as response:
            return json.loads(response.read().decode() or "{}")
    except (urllib.error.URLError, OSError, ValueError):
        return {}


def find_target(host="", deadline_seconds=25, cancelled=None):
    """反复找，直到有人应答或超时。

    刚点「开始分发」那台还在算清单，此时广播是没人理的；以前就一次性问一轮，
    于是人看到的是「同网段没有找到」——而那台电脑一分钟后就绪了。

    只找到自己（同一台电脑上既开分发又点接收）时给一句明确的话：那种情况的
    请求主端不会登记，等下去只是白等。
    """
    from .discovery import announce

    deadline = time.time() + deadline_seconds
    only_self = False
    while True:
        found = announce(unicast=host)
        others = [item for item in found if not item.get("self")]
        only_self = bool(found) and not others
        if host:
            hit = next((item for item in others if item["host"] == host), None)
            if hit:
                return hit
        elif others:
            return others[0]
        if time.time() >= deadline or (cancelled is not None and cancelled.is_set()):
            if only_self:
                raise HandoffError("这台电脑自己就在分发。请到另一台电脑上点「查找主电脑并接收」，"
                                   "接收端和分发端不能是同一份数据。")
            return None
        time.sleep(1.0)


def wait_pair(host, token, seconds=300, port=0, on_wait=None, cancelled=None,
              scheme="http", ssl_context=None):
    """等主电脑点「允许」，返回配对码；拒绝/过期立刻返回空串。

    ``on_wait`` 每秒回调一次已等待的秒数，界面靠它显示「已等待 12 秒」，
    而不是一个不动的圈。
    """
    from .discovery import ask_pair

    deadline = time.time() + seconds
    started = time.time()
    while time.time() < deadline:
        if cancelled is not None and cancelled.is_set():
            return ""
        # 新版本走 HTTP；连不上（例如对端是 0.10.x）就退回 UDP 老路。
        answer = (access_state(host, port, token, scheme=scheme, ssl_context=ssl_context)
                  if port else {})
        if not answer:
            answer = ask_pair(host, token)
        state = str(answer.get("state") or "")
        if answer.get("code"):
            return answer["code"]
        if state in (DENIED, EXPIRED):
            return ""
        if on_wait is not None:
            on_wait(round(time.time() - started, 1))
        time.sleep(0.8)
    return ""


def receive_main(argv=None):
    parser = argparse.ArgumentParser(prog="handoff-receive", description="从同网段的主电脑接收声笺程序与模型")
    parser.add_argument("--host", default="", help="主电脑的局域网地址；留空则自动发现在同网段的声笺")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--scheme", choices=("http", "https"), default="http",
                        help="主电脑连接协议；TLS 主端用 https")
    parser.add_argument("--ca", default="", help="HTTPS 时信任的 CA/证书路径（自签证书用）")
    parser.add_argument("--insecure", action="store_true", help="HTTPS 不校验证书（仅调试）")
    parser.add_argument("--code", default="", help="配对码；留空则向主电脑申请授权，等对方点「允许」")
    parser.add_argument("--wait", type=int, default=180, help="等待主电脑确认的秒数")
    parser.add_argument("--data-dir", type=Path, default=None, help="目标数据目录，默认与安装版一致")
    parser.add_argument("--install-dir", type=Path, default=None, help="目标程序目录")
    parser.add_argument("--no-resume", action="store_true", help="忽略已存在的文件，全部重收")
    args = parser.parse_args(argv)
    if "://" in args.host:
        args.scheme, args.host = args.host.split("://", 1)
    context = None
    if args.scheme == "https":
        if args.insecure:
            context = ssl._create_unverified_context()       # noqa: SLF001 - 显式调试开关
        else:
            try:
                context = ssl.create_default_context(cafile=args.ca or None)
            except (OSError, ssl.SSLError) as exc:
                print(f"CA 证书加载失败：{exc}", file=sys.stderr)
                return 1

    from ..data_paths import default_data_dir
    from ..runtime import frozen, project_root

    if not (args.host and args.port and args.code):
        target = discover_target(args.host)
        if target is None:
            print("没有在同网段找到正在分发的声笺。请确认主电脑已点「开始分发」，"
                  "或手动指定 --host / --port / --code。", file=sys.stderr)
            return 1
        args.host, args.port = target["host"], target["port"]
        print(f"找到 {target['name'] or '主电脑'}（{args.host}）："
              f"{target['files']} 个文件 / {target['bytes'] / 1024 ** 3:.1f} GB", flush=True)
        if not args.code:
            args.code = wait_pair(args.host, target["token"], args.wait, port=args.port,
                                  scheme=args.scheme, ssl_context=context,
                                  on_wait=lambda seconds: print(f"\r等待主电脑点「允许」… {seconds:.0f}s",
                                                                end="", flush=True))
            print()
            if not args.code:
                print("主电脑没有允许这次接入（被拒绝或超时）。请点「允许」后重试。", file=sys.stderr)
                return 1

    data_dir = args.data_dir or default_data_dir()
    install_dir = args.install_dir or (project_root() if frozen() else Path.cwd())
    base = f"{args.scheme}://{args.host}:{args.port}/{args.code}"

    def log(text):
        print(text, flush=True)

    last = [0.0]

    def progress(done, total, name):
        now = time.time()
        if now - last[0] < 0.5 and done < total:
            return
        last[0] = now
        sys.stdout.write(f"\r{name[:48]:<50} {done / 1024 ** 2:7.1f} / {total / 1024 ** 2:.1f} MB")
        sys.stdout.flush()

    try:
        result = receive(base, data_dir, install_dir, log, progress, resume=not args.no_resume,
                         ssl_context=context)
    except HandoffError as exc:
        print(f"\n接收失败：{exc}", file=sys.stderr)
        return 1
    print()
    log(f"完成：接收 {result['downloaded']} 个，跳过 {result['skipped']} 个。")
    relocated = result["relocated"]
    log(f"路径修复：venv {len(relocated['venv'])} 个，config.json {'已更新' if relocated['config'] else '无需更新'}，"
        f"数据库 {relocated['database_rows']} 行。")
    if relocated.get("batch_only"):
        log("这台机器只带批量资产：声音预设已改指本地 HF 权重，单条生成与原生回退不可用。")
    return 0


if __name__ == "__main__":
    raise SystemExit(receive_main())
