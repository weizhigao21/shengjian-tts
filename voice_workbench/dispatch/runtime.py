"""从机「运行库」自检：五行灯，决定这台电脑现在能不能接活。

为什么不直接把设置页那堆字段搬过来：从机窗口只有 420 px 宽，而设置页的引擎
卡片有十来行。用户在这台电脑上只需要回答一个问题——「能不能干活，不能的话
缺什么」。所以这里把引擎、CUDA 运行库、批量模型、音色路径、批量后端压成五行，
`blocker` 取第一块短板，界面只显示这一句。

`engines.listing()` 会读 PE 导入表（有 lru_cache，但首次仍要几十毫秒），
所以整份报告缓存 60 秒；界面 1.2 秒轮询一次也不会把它变成 CPU 热点。
"""
from __future__ import annotations

import time
from pathlib import Path


class RuntimeReport:
    def __init__(self, manager, clock=time.time, ttl: float = 60.0):
        self.manager = manager
        self.clock = clock
        self.ttl = float(ttl)
        self._cached: dict | None = None
        self._stamp = 0.0

    def report(self, force: bool = False) -> dict:
        now = self.clock()
        if not force and self._cached is not None and now - self._stamp < self.ttl:
            return self._cached
        value = self._build()
        self._cached, self._stamp = value, now
        return value

    def _build(self) -> dict:
        items = [self._engine(), self._cuda(), self._model(), self._paths(), self._batch()]
        short = next((item for item in items if not item["ok"]), None)
        return {"ready": short is None, "blocker": "" if short is None else short["detail"],
                "items": items, "checked": int(self.clock())}

    # -- 四项 --------------------------------------------------------------
    # `text` 是那一行右侧的短标签（420 px 窗口里放不下整句），
    # `detail` 才是「怎么办」——它进卡片底部的说明行，只显示第一条短板。
    def _engine(self) -> dict:
        try:
            listing = self.manager.models.engines.listing()
        except Exception as exc:                     # noqa: BLE001 - 自检不该让界面挂掉
            return {"key": "engine", "label": "推理程序", "ok": False,
                    "text": "读取失败", "detail": f"读取引擎信息失败：{exc}"}
        options = listing.get("options") or []
        installed = next((option for option in options if option.get("installed")), None)
        if installed is None:
            return {"key": "engine", "label": "推理程序", "ok": False,
                    "text": "缺少",
                    "detail": "缺少推理程序，请先在「设置 → 引擎」里下载，再用「设备间复制」重新交接一次。"}
        return {"key": "engine", "label": "推理程序", "ok": True,
                "text": f"已就绪 · {installed.get('version') or '未知版本'}", "detail": ""}

    def _cuda(self) -> dict:
        try:
            options = (self.manager.models.engines.listing().get("options") or [])
        except Exception:                            # noqa: BLE001
            return {"key": "cuda", "label": "CUDA 运行库", "ok": False,
                    "text": "读取失败", "detail": "读取 CUDA 运行库信息失败。"}
        installed = next((option for option in options if option.get("installed")), None)
        if installed is None:
            return {"key": "cuda", "label": "CUDA 运行库", "ok": False,
                    "text": "未安装", "detail": "CUDA 运行库随推理程序一起下载。"}
        archives = installed.get("archives") or []
        # 第 0 个归档是推理程序本体，第 1 个是 CUDA 运行库；顺序由引擎包定义。
        runtime = archives[1] if len(archives) > 1 else None
        if runtime is None:
            return {"key": "cuda", "label": "CUDA 运行库", "ok": True,
                    "text": "这一版引擎自带", "detail": ""}
        if not runtime.get("verified"):
            return {"key": "cuda", "label": "CUDA 运行库", "ok": False,
                    "text": "未通过验证", "detail": "CUDA 运行库没有通过验证，请在设置里重新下载一次。"}
        return {"key": "cuda", "label": "CUDA 运行库", "ok": True, "text": "已就绪", "detail": ""}

    def _model(self) -> dict:
        try:
            voices = self.manager.config.voices()
        except Exception:                            # noqa: BLE001
            voices = []
        try:
            folder = Path(str(self.manager.batch.settings.model_dir or ""))
        except Exception:                            # noqa: BLE001
            folder = Path("")
        if not voices:
            return {"key": "model", "label": "批量模型", "ok": False,
                    "text": "没有音色", "detail": "这台电脑还没有音色，请先在主电脑上做一次「设备间复制」。"}
        if not folder.is_dir():
            return {"key": "model", "label": "批量模型", "ok": False,
                    "text": "目录不存在", "detail": "设置里指向的模型目录不存在，请重新接收一次资产。"}
        weights = list(folder.glob("*.safetensors")) or list(folder.glob("**/*.safetensors"))
        if not weights:
            return {"key": "model", "label": "批量模型", "ok": False,
                    "text": "没有权重", "detail": "模型目录里没有权重文件，请重新接收一次资产。"}
        # 说出「哪一份」。0.6B 与 1.7B 是两套完整权重，目录名只差两个字符，
        # 界面若只写「已就位 · 3 个音色」，用错了哪一份谁也不知道。
        return {"key": "model", "label": "批量模型", "ok": True,
                "text": f"{_weight_label(folder)} · {len(voices)} 个音色",
                "path": str(folder), "detail": ""}

    def _paths(self) -> dict:
        """音色里记的绝对路径还在不在。

        这一项专门补「批量跑一半整批失败、界面只说语音服务异常」那种情况：模型
        实体会随引擎升级搬进 `models/versions/<哈希>/`，便携目录 `C:\\DIY\\声笺\\data`
        会被删，`%TEMP%` 别名会被系统清理，而音色卡片存的是当时那台机器的绝对路径。
        生成时 `voice_paths.repair` 会按同名找回并纠正，这里负责把结果**提前**显示出来：
        找得回来给绿灯（写清楚纠正了几处），找不回来才是红灯。
        """
        from ..voice_paths import repair

        try:
            voices = self.manager.config.voices()
        except Exception:                            # noqa: BLE001
            voices = []
        if not voices:
            return {"key": "paths", "label": "音色路径", "ok": True, "text": "暂无音色", "detail": ""}
        try:
            root = Path(self.manager.root)
        except Exception:                            # noqa: BLE001
            root = Path(".")
        healed = lost = 0
        first = ""
        for voice in voices:
            for note in repair(voice, root)[1]:
                if "已纠正" not in note and "仍找不到" not in note:
                    continue
                if "已纠正" in note:
                    healed += 1
                else:
                    lost += 1
                first = first or note
        if lost:
            return {"key": "paths", "label": "音色路径", "ok": False, "text": f"{lost} 处路径丢失",
                    "detail": "音色记录的模型或推理程序已经找不到，重新接收一次资产，或在设置里重选模型。",
                    "sample": first}
        if healed:
            return {"key": "paths", "label": "音色路径", "ok": True, "text": f"自动纠正 {healed} 处",
                    "detail": f"路径随目录搬过家，生成时会自动改用同名文件：{first}", "sample": first}
        return {"key": "paths", "label": "音色路径", "ok": True, "text": f"{len(voices)} 个音色就位", "detail": ""}

    def _batch(self) -> dict:
        try:
            status = self.manager.batch.status(compact=True)
        except Exception as exc:                     # noqa: BLE001
            return {"key": "batch", "label": "批量后端", "ok": False,
                    "text": "读取失败", "detail": f"读取批量后端状态失败：{exc}"}
        if not status.get("ready"):
            return {"key": "batch", "label": "批量后端", "ok": False, "text": "不可用",
                    "detail": status.get("reason") or "批量环境不可用。"}
        return {"key": "batch", "label": "批量后端", "ok": True,
                "text": "已加载" if status.get("loaded") else "可用 · 首次要加载模型", "detail": ""}


def _weight_label(folder: Path, short: int = 6) -> str:
    """把权重目录压成「1.7B/fd4b25」这种能在一行里认出来的样子。

    qwen-batch 下面是「尺寸 / 修订号」两层：只写尺寸会漏掉半路换了修订号，
    只写哈希又看不出是 0.6B 还是 1.7B。两层各取一段，7 到 13 个字符。
    """
    name = folder.name or ""
    parent = folder.parent.name or ""
    if parent and parent.lower() != "qwen-batch":
        return f"{parent}/{name[:short]}" if name else parent
    return name[:24] or "批量模型"


__all__ = ["RuntimeReport"]
