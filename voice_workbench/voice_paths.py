"""音色里记录的绝对路径失效时，按文件名在数据目录（和安装目录）里把它找回来。

为什么要这一层：音色卡片里存的是当时那台机器、那个数据目录下的绝对路径。引擎升级
换版本目录、数据目录搬家、`C:\\DIY\\声笺\\data` 这种便携目录被删掉，都会让记录指向
一个已经不存在的位置——引擎侧只会回一句 `model path does not exist`，整批任务跟着失败，
而文件其实就在旁边，只是换了个目录。

规则很保守：只在「原路径现在不存在」时才扫盘；按**文件名完全一致**匹配，目录记录配目录、
文件记录配文件；一个字段最多纠正一次；找不到就原样保留并说明，绝不猜一个相似的名字。
"""
from pathlib import Path

FIELDS = ("model_dir", "engine_executable", "reference_audio", "emotion_reference_audio")
LABELS = {"model_dir": "模型", "engine_executable": "推理程序",
          "reference_audio": "参考音频", "emotion_reference_audio": "演绎参考"}


def _areas(field, root):
    """按字段给出搜索范围；顺序即优先级，越靠前越像「本人」。"""
    root = Path(root)
    if field == "model_dir":
        return [root / "models" / "versions", root / "models", root / "runtime"]
    if field == "engine_executable":
        from . import runtime
        return [root / "runtime" / "downloads", root / "runtime",
                runtime.project_root() / "data" / "runtime" / "downloads",
                runtime.project_root() / "data" / "runtime"]
    return [root / "voices", root / "recognition", root / "audio-editor"]


def locate(field, value, root):
    """在搜索范围里按文件名找一个存在的同名条目；找不到返回 None。

    记录里既可能是文件（`.gguf`、参考音频、exe），也可能是目录（批量模型权重所在的
    `1.7B/<哈希>/`）。按原值的样子找同类型的目标，别把目录换成同名文件。
    """
    name = Path(str(value or "")).name
    if not name:
        return None
    want_dir = not Path(name).suffix
    for area in _areas(field, root):
        try:
            if not area.is_dir():
                continue
            for path in area.rglob(name):
                if path.is_dir() if want_dir else path.is_file():
                    return path
            # 音频目录文件多，只认顶层同名，避免整棵目录树被扫。
            if not want_dir and field != "model_dir" and field != "engine_executable":
                for path in area.glob(name):
                    if path.is_file():
                        return path
        except OSError:
            continue
    return None


def repair(voice, root):
    """返回 (修正后的 voice, 说明列表)。说明列表为空表示什么都没动。"""
    notes, fixed = [], {}
    for field in FIELDS:
        value = str(voice.get(field) or "").strip()
        if not value:
            continue
        path = Path(value)
        try:
            if path.exists():                             # 目录记录（批量权重）也算就位
                continue
        except OSError:                       # 路径本身非法：不做纠正，交给 check_voice 说明
            continue
        found = locate(field, value, root)
        if found is None:
            notes.append(f"{LABELS[field]}仍找不到：{value}")
            continue
        fixed[field] = str(found)
        notes.append(f"{LABELS[field]}已纠正：{value} → {found}")
    if not fixed and not notes:
        return voice, []
    return ({**voice, **fixed} if fixed else voice), notes
