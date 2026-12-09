"""Give legacy Windows native loaders ASCII paths without copying model weights.

别名目录的位置：`stable_root` 给定时用它底下的 `aliases/<实例号>`，否则退回 `%TEMP%`。
用稳定根是因为这些硬链接指向正在被引擎懒加载的权重：把 `%TEMP%` 一清，引擎就报
`model path does not exist`，一整批在途任务当场失败（v0.19.15 及之前正是这种断法）。

生命周期没有变：一份 NativePaths 对应一次引擎进程，close() 之后别名与配置都会被删掉；
只有崩溃留下的旧目录会晚一些清（超过 7 天，删不动就跳过——别的引擎还在映射它）。
"""
import os
from pathlib import Path
import shutil
import tempfile
import time
import uuid

from .errors import VoiceError

STALE_AFTER_DAYS = 7


def ascii_ancestor(path):
    """从 path 往上找第一个可以拼出全英文路径的祖先；没有则 None。"""
    for ancestor in [Path(path), *Path(path).parents]:
        if str(ancestor).isascii():
            return ancestor
    return None


def stable_alias_root(data_dir=None):
    """给别名挑一个不会被「清理临时文件」顺手带走的 ASCII 目录。

    优先 `SHENGJIAN_NATIVE_ROOT`；否则用数据目录往上第一个英文祖先下的
    `shengjian-native`（本机即 `C:\\Users\\wei\\AppData\\Local\\shengjian-native`）。
    拼不出英文路径时返回 None，调用方退回临时目录。
    """
    override = (os.environ.get("SHENGJIAN_NATIVE_ROOT") or "").strip()
    if override:
        candidate = Path(override)
        return candidate if str(candidate).isascii() else None
    if not data_dir:
        return None
    ancestor = ascii_ancestor(Path(data_dir))
    if ancestor is None:
        return None
    folder = ancestor / "shengjian-native"
    return folder if str(folder).isascii() else None


class NativePaths:
    def __init__(self, stable_root=None):
        self.token = uuid.uuid4().hex[:8]
        self.stable = None
        if stable_root and str(stable_root).isascii():
            try:
                (Path(stable_root) / "aliases").mkdir(parents=True, exist_ok=True)
                self.stable = Path(stable_root)
            except OSError:
                self.stable = None
        if self.stable is not None:
            self._sweep()
            self.root = self.stable / "aliases" / self.token
            self.root.mkdir(parents=True, exist_ok=True)
            if not str(self.root).isascii():               # 理论上不会发生：稳定根已是 ASCII
                self.root.rmdir()
                self.stable = None
        if self.stable is None:
            self.root = Path(tempfile.mkdtemp(prefix="shengjian-native-"))
            if not str(self.root).isascii():
                self.root.rmdir()
                raise VoiceError("NATIVE_PATH_ENCODING", "系统临时目录含非 ASCII 字符",
                                 "设置 TMP 为可写的英文路径后重启程序。", "模型路径准备")
        self.roots = [self.root]
        self.directories = []
        self.files = []

    def _sweep(self):
        """清掉崩溃或被强杀留下的旧别名目录；删不动（还被映射）就原样留着。"""
        cutoff = time.time() - STALE_AFTER_DAYS * 86400
        base = self.stable / "aliases"
        try:
            stale = [p for p in base.iterdir() if p.is_dir() and p.stat().st_mtime < cutoff]
        except OSError:
            return
        for folder in stale:
            try:
                shutil.rmtree(folder)
            except OSError:
                continue

    def model(self, path):
        source = Path(path).absolute()
        if os.name != "nt" or str(source).isascii():
            return str(source)
        filename = source.name if source.name.isascii() else "model.gguf"
        folder = self.root
        alias = folder / filename
        try:
            self._link(source, alias)
        except OSError as primary:
            # Hard links must be on the model's volume. Directory junctions
            # cannot help: this engine canonicalizes them back to the Unicode path.
            folder = self._cross_volume(source, filename)
            if folder is None:
                raise VoiceError("NATIVE_PATH_ENCODING", f"无法准备模型兼容路径：{primary}",
                                 "检查临时目录权限和磁盘是否支持硬链接，或将模型放在英文路径中。",
                                 "模型路径准备") from primary
            alias = folder / filename
        self.files.append(alias)
        # Legacy GGUF packages may refer to sidecars relative to the model.
        for name in ("config.json", "config.yaml", "voices.json", "vocab.json", "merges.txt", "tokenizer.json",
                     "tokenizer_config.json", "generation_config.json", "speech_tokenizer/config.json",
                     "speech_tokenizer/model.gguf", "speech_tokenizer/model.safetensors"):
            original = source.parent / name
            if not original.is_file():
                continue
            target = folder / name
            if not target.parent.is_dir():
                target.parent.mkdir()
                self.directories.append(target.parent)
            try:
                self._link(original, target)
            except OSError:
                continue
            self.files.append(target)
        return str(alias)

    def _cross_volume(self, source, filename):
        """模型在另一块卷上：沿它的英文祖先另开一个临时目录重试；失败返回 None。"""
        for ancestor in source.parents:
            if not str(ancestor).isascii():
                continue
            candidate = None
            try:
                candidate = Path(tempfile.mkdtemp(prefix="shengjian-native-", dir=ancestor))
                self._link(source, candidate / filename)
            except OSError:
                if candidate:
                    shutil.rmtree(candidate, ignore_errors=True)
                continue
            self.roots.append(candidate)
            return candidate
        return None

    def _link(self, source, alias):
        """建立硬链接；已经指向同一份就复用，指向别的内容就重建。

        引擎是懒加载的：别名如果在运行中被外部清理掉，下一次请求才会炸。重建让
        「重启引擎」这条恢复路径真的能恢复，而不是继续拿一个死路径。
        """
        if alias.exists():
            try:
                if os.path.samefile(alias, source):
                    return
            except OSError:
                pass
            alias.unlink(missing_ok=True)
        os.link(source, alias)

    def config(self, value):
        from .config import atomic_json
        path = self.root / "engine-server.json"
        self.files.append(path)
        atomic_json(path, value)
        return path

    def close(self):
        # Unlink only our files. Never recursively traverse or delete a model directory.
        remaining = []
        for file in self.files:
            try:
                file.unlink(missing_ok=True)
            except OSError:
                # Another replica can still map the same hard-linked weights on Windows.
                remaining.append(file)
        self.files = remaining
        for folders in (self.directories, self.roots):
            survivors = []
            for folder in reversed(folders):
                try:
                    folder.rmdir()
                except FileNotFoundError:
                    pass
                except OSError:
                    survivors.append(folder)
            folders[:] = reversed(survivors)
        return not (self.files or self.directories or self.roots)
