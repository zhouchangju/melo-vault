"""Local labels that can support a mix without inferring audio properties."""

import re
from dataclasses import dataclass

from .mix_spec import SCENES, normalize

INSTRUMENTAL = frozenset({"instrumental", "纯音乐", "器乐", "器乐曲", "无人声"})
_AMBIENT = frozenset({"ambient", "氛围", "轻音乐", "lo-fi", "lofi"})
_STEADY = _AMBIENT | {"舒缓", "安静", "平稳", "平静", "助眠", "轻柔", "steady", "chillout"}
_ENERGIZING = frozenset({
    "edm", "dance", "电子舞曲", "舞曲", "运动", "健身", "提神", "热血", "高能量", "energizing",
})
_LESS_VOCALS = INSTRUMENTAL | {"少人声", "低人声", "less vocals", "low vocals"}
_VOCALS = frozenset({"人声", "高人声", "多人声", "vocal", "vocals", "有人声", "演唱"})
_SCENE_TAGS = {
    "coding": INSTRUMENTAL | _AMBIENT,
    "focus": INSTRUMENTAL | _AMBIENT,
    "study": INSTRUMENTAL | _AMBIENT,
    "relax": _AMBIENT | {"舒缓"},
    "sleep": _AMBIENT | {"助眠"},
    "workout": _ENERGIZING,
    "calm": _STEADY,
    "sad": {"伤感", "忧伤", "sad"},
    "happy": {"轻快", "快乐", "happy"},
    "night_drive": {"夜行", "深夜开车", "夜间公路", "night drive"},
}
_SINGING_LABELS = {"可跟唱", "可唱", "我能唱", "适合唱歌"}
_FEATURE_TAGS = {
    "less_vocals": (_LESS_VOCALS, _VOCALS),
    "energizing": (_ENERGIZING, _STEADY),
    "steady": (_STEADY, _ENERGIZING),
}


def historical_hint(names, words):
    for name in sorted(names):
        normalized = normalize(name)
        for word in words:
            if word.isascii():
                if re.search(rf"\b{re.escape(word)}\b", normalized):
                    return name
            elif any(
                not normalized[:match.start()].endswith(("非", "无", "不要", "不是", "并非", "不含", "不适合"))
                for match in re.finditer(re.escape(word), normalized)
            ):
                return name
    return None


def scene_hint(scene, tags, genres, names):
    words = set(SCENES.get(scene, (scene,))) | {scene}
    if scene == "singing":
        related = words | _SINGING_LABELS
        if tags & related:
            return 3.0, "手工跟唱标签"
        source = historical_hint(names, related)
        return (2.4, f"QQ 歌单名称线索 · {source}") if source else (0.0, "")
    if words & tags:
        return 3.0, "手工场景标注"
    related = words | _SCENE_TAGS.get(scene, set())
    if (tags | genres) & related:
        return 1.9, "流派或标签和场景有一定关联，可能适合"
    source = historical_hint(names, related)
    if source:
        return 2.4, f"QQ 歌单名称线索 · {source}，可能适合"
    return 0.0, ""


@dataclass(frozen=True)
class Cue:
    weight: float
    reason: str

    @property
    def label(self):
        if self.weight > 0:
            return "有支持线索"
        if self.weight < 0:
            return "可能偏离偏好"
        return "信息未知"


def feature_cue(feature, tags, genres, names, feedback):
    positive, negative = _FEATURE_TAGS[feature]
    actions = {row["action"] for row in feedback if row["scene"] == feature}
    for yes, no, strong, source in (
        (actions & {"fit", "like"}, actions & {"avoid", "dislike"}, 5.0, "手工反馈"),
        (tags & positive, tags & negative, 4.0, "手工标签"),
        (genres & positive, genres & negative, 3.0, "曲库流派标签"),
    ):
        if yes and no:
            return Cue(0.0, f"{source}有冲突")
        if yes or no:
            return Cue(strong if yes else -strong, source)
    source = historical_hint(names, positive)
    if feature != "less_vocals" and historical_hint(names, negative):
        if source:
            return Cue(0.0, "QQ 歌单名称线索有冲突")
        return Cue(-1.25, "QQ 歌单名称有相反的能量线索")
    if source:
        return Cue(1.25, f"QQ 歌单名称线索 · {source}")
    return Cue(0.0, "")
