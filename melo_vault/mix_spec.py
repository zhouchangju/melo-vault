"""Validated rules for dynamic mixes and the local Chinese request grammar."""

import re
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, fields

from . import catalog


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def require_text(value, label, *, maximum=200, empty=False) -> str:
    if (
        not isinstance(value, str)
        or len(value) > maximum
        or any(unicodedata.category(char) in ("Cc", "Cs") for char in value)
        or (not empty and not value.strip())
    ):
        raise ValueError(f"{label}需要有效文本")
    return value.strip()


SCENES = {
    "coding": ("coding", "写代码", "编程", "码代码"),
    "focus": ("focus", "专注", "深度工作"),
    "study": ("study", "学习", "复习", "备考", "omscs", "托福", "toefl"),
    "relax": ("relax", "放松", "休息", "舒缓"),
    "sleep": ("sleep", "睡觉", "睡前", "助眠"),
    "workout": ("workout", "运动", "跑步", "健身", "提神", "热血"),
    "calm": ("calm", "安静", "平静"),
    "sad": ("sad", "伤感", "难过"),
    "happy": ("happy", "开心", "轻快", "快乐"),
    "commute": ("commute", "通勤", "开车", "在路上", "上下班路上", "上班路上", "下班路上"),
    "night_drive": ("night_drive", "晚上开车", "夜晚开车", "夜间开车", "夜间驾车", "夜驾"),
}
_SCENE_ALIASES = {name: scene for scene, names in SCENES.items() for name in names}
ENERGY_LABELS = {"energizing": "提神", "steady": "平稳"}


def canonical_scene(value) -> str:
    scene = normalize(require_text(value, "场景", empty=True))
    return _SCENE_ALIASES.get(scene, scene)


@dataclass(frozen=True)
class MixSpec:
    include_history: tuple[str, ...] = ()
    include_current: tuple[str, ...] = ()
    exclude_current: tuple[str, ...] = ()
    exclude_history: tuple[str, ...] = ()
    prefer_history: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()
    titles: tuple[str, ...] = ()
    exclude_titles: tuple[str, ...] = ()
    albums: tuple[str, ...] = ()
    exclude_albums: tuple[str, ...] = ()
    artists: tuple[str, ...] = ()
    exclude_artists: tuple[str, ...] = ()
    genres: tuple[str, ...] = ()
    exclude_genres: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    exclude_tags: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    exclude_labels: tuple[str, ...] = ()
    liked_only: bool = False
    playable_only: bool = False
    instrumental_only: bool = False
    prefer_less_vocals: bool = False
    prefer_steady: bool = False
    energy_sequence: tuple[str, ...] = ()
    limit: int = 20
    scene: str = ""
    exclude_recent_days: int = 0
    target_minutes: float | None = None
    mode: str = "balanced"
    seed: str = ""

    @classmethod
    def validate(cls, raw: dict) -> "MixSpec":
        if not isinstance(raw, dict) or raw.keys() - {field.name for field in fields(cls)}:
            raise ValueError("规则必须是 JSON 对象，且只能使用支持的字段（见 docs/mixes.md）")
        values = {}
        for field in fields(cls):
            name = field.name
            if name not in raw:
                continue
            value = raw[name]
            if isinstance(field.default, tuple):
                if not isinstance(value, list) or len(value) > 100:
                    raise ValueError(f"{name}需要文本数组，最多 100 项")
                value = tuple(require_text(entry, name) for entry in value)
                if name != "energy_sequence":
                    value = tuple(dict.fromkeys(value))
            elif type(field.default) is bool and type(value) is not bool:
                raise ValueError(f"{name}需要布尔值")
            values[name] = value

        spec = cls(**values)
        for name, low, high in (("limit", 1, 1000), ("exclude_recent_days", 0, 36500)):
            value = getattr(spec, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name}需要 {low} 至 {high} 的整数")
        minutes = spec.target_minutes
        if minutes is not None and (
            type(minutes) not in (int, float) or not 0 < minutes <= 1440
        ):
            raise ValueError("target_minutes需要大于 0 且不超过 1440 的数字")
        if spec.energy_sequence and (
            minutes is None or len(spec.energy_sequence) != 2
            or any(value not in ENERGY_LABELS for value in spec.energy_sequence)
        ):
            raise ValueError("energy_sequence 需要指定 target_minutes，并按前后半段提供两个 energizing 或 steady")
        if minutes is not None:
            values.setdefault("limit", 1000)
        if spec.mode not in ("balanced", "favorites", "discover", "old", "random"):
            raise ValueError("mode需要 balanced、favorites、discover、old 或 random")
        values["scene"] = canonical_scene(spec.scene)
        values["seed"] = require_text(spec.seed, "seed", empty=True)
        return cls(**values)

    def json(self) -> dict:
        return {
            name: list(value) if isinstance(value, tuple) else value
            for name, value in asdict(self).items()
        }


def _number(text):
    if text.isascii():
        return int(text)
    digits = dict(zip("零一二三四五六七八九", range(10))) | {"两": 2}
    value = 0
    digit = 0
    for char in text:
        if char in digits:
            digit = digits[char]
        else:
            value += (digit or 1) * {"十": 10, "百": 100}[char]
            digit = 0
    number = value + digit
    if number < 10 and len(text) > 1:
        raise ValueError("请用阿拉伯数字明确数量或时长")
    return number


_NUM = r"(?:[0-9]{1,5}|[零一二两三四五六七八九十百]{1,5})"
_PUNCT = r"[\s,，。！？?、；;]+"
_SCENE_WORDS = "|".join(sorted(map(re.escape, _SCENE_ALIASES), key=len, reverse=True))
_LIST = r'[「『“"]([^」』”"]+)[」』”"]'
_LIST_SCOPE = r"(?:歌单\s*)?"
_OLD = r"(?:以前的?|历史的?|过去的?|曾经的?)"
_CURRENT = r"(?:现在的?|当前的?|目前的?)"
_SCOPE = rf"({_OLD}|{_CURRENT})?\s*" + _LIST_SCOPE + _LIST
_PLAYLIST_ERROR = "QQ 歌单名称未知或有重名，请用 melo lists --history 核对并指定 id:ID"
_REQUEST_PREFIX = r"(?:我想听|想听|给我来|给我|推荐|来)\s*"
_CONSTRAINT = r"^(?:不要|别|排除|避开|拒绝|必须|只能|只要|不含|不在|去掉)"


class PlaylistIndex:
    def __init__(self, rows):
        self.current = defaultdict(set)
        self.history = defaultdict(dict)
        self.current_ids = set()
        self.last_seen = {}
        for row in rows:
            name = normalize(row["name"])
            playlist_id = row["playlist_id"]
            stamp = (row["snapshot_at"], row["snapshot_id"])
            self.history[name].setdefault(playlist_id, stamp)
            self.last_seen[playlist_id] = stamp
            if row["current"]:
                self.current_ids.add(playlist_id)
                self.current[name].add(playlist_id)

    def resolve(self, reference, scope):
        if reference.startswith("id:"):
            playlist_id = reference[3:]
            if playlist_id not in self.last_seen:
                raise ValueError("找不到规则指定的 QQ 歌单 ID")
            if scope == "auto":
                scope = "current" if playlist_id in self.current_ids else "history"
            return scope, playlist_id

        name = normalize(reference)
        current = self.current.get(name, set())
        history = self.history.get(name, {})
        if scope == "auto":
            scope = "current" if current else "history"
        matches = (current or history.keys()) if scope == "current" else history.keys()
        if scope == "history" and len(matches) > 1:
            retired = matches - self.current_ids
            if len(retired) == 1:
                old = next(iter(retired))
                if all(self.last_seen[old] < history[other] for other in matches - retired):
                    matches = retired
        if len(matches) != 1:
            raise ValueError(_PLAYLIST_ERROR)
        return scope, next(iter(matches))


def parse(conn, text: str) -> dict:
    """Translate the supported Chinese clauses into the same JSON rules as --spec."""
    text = unicodedata.normalize("NFKC", require_text(text, "选歌请求", maximum=1000))
    original = text
    spec = {}
    playlists = None

    def consume(pattern, accept):
        nonlocal text
        text = re.sub(pattern, lambda match: (accept(match), "\x00")[1], text, flags=re.IGNORECASE)

    def append(field, value):
        spec.setdefault(field, []).append(value)

    def assign(field, value):
        if field in spec and spec[field] != value:
            raise ValueError("请求里有冲突的条件，请分别选歌或使用 --spec")
        spec[field] = value

    def playlist_index():
        nonlocal playlists
        if playlists is None:
            playlists = PlaylistIndex(catalog.lists(conn, history=True))
        return playlists

    def append_playlist(operation, scope, reference):
        scope, playlist_id = playlist_index().resolve(reference, scope)
        append(f"{operation}_{scope}", f"id:{playlist_id}")

    def playlist_clause(match, operation, default_scope):
        marker, reference = match.groups()
        if marker:
            scope = "history" if re.fullmatch(_OLD, marker) else "current"
        else:
            scope = default_scope
        append_playlist(operation, scope, reference)

    consume(r"(?:参考|优先)(?:从)?\s*(?:" + _OLD + r")?\s*" + _LIST_SCOPE + _LIST,
            lambda m: append_playlist("prefer", "history", m[1]))
    consume(r"(?:参考|优先)(?:从)?(?:备考)?(?:以前(?:备考)?|过去(?:备考)?)(托福|toefl)(?:时)?(?:收藏|收集|保存)的歌",
            lambda m: append("prefer_history", _study_playlist(playlist_index(), m[1])))
    consume(r"(?:没放进|不在|排除|不要|避开|去掉|没加入)\s*" + _SCOPE,
            lambda m: playlist_clause(m, "exclude", "current"))
    consume(r"(?:从|来自)\s*" + _SCOPE + r"(?:的?歌单[里中])?",
            lambda m: playlist_clause(m, "include", "auto"))
    consume(r"(?:同时在|且在|并在|也在)\s*" + _SCOPE,
            lambda m: playlist_clause(m, "include", "current"))
    consume(r"^" + _LIST_SCOPE + _LIST + r"$", lambda m: append_playlist("include", "auto", m[1]))

    for label, field in (("歌手", "artists"), ("专辑", "albums"), ("流派", "genres"),
                         ("风格", "genres"), ("标签", "tags"), ("分类", "labels")):
        consume(r"(不要|排除|避开)?\s*" + label + r"\s*[:=]?\s*" + _LIST,
                lambda m, field=field: append("exclude_" + field if m[1] else field, m[2]))
    consume(r"(不要|排除|避开)?\s*《([^》]+)》",
            lambda m: append("exclude_titles" if m[1] else "titles", m[2]))
    consume(r"(?:避开|排除|不要|跳过|不重复)\s*最近\s*(" + _NUM + r")\s*天(?:内)?(?:听过|播放过|播过)的?(?:歌|音乐)?",
            lambda m: assign("exclude_recent_days", _number(m[1])))
    consume(r"(?:半小时|半个小时)", lambda m: assign("target_minutes", 30))
    consume(r"(" + _NUM + r")\s*(?:分钟|分)", lambda m: assign("target_minutes", _number(m[1])))
    consume(r"(" + _NUM + r")\s*(?:个)?小时", lambda m: assign("target_minutes", _number(m[1]) * 60))
    consume(r"(" + _NUM + r")\s*首", lambda m: assign("limit", _number(m[1])))
    consume(r"(?:几首|几曲)", lambda m: assign("limit", 5))
    consume(r"(?:尽量\s*(?:少(?:一?点)?人声|无人声|纯音乐)|少人声)",
            lambda m: assign("prefer_less_vocals", True))
    consume(r"(?:^|(?<=[\x00,，、；;]))\s*轻一?点(?=$|[\x00,，。！？?；;])",
            lambda m: assign("prefer_steady", True))
    energy_terms = {label: value for value, label in ENERGY_LABELS.items()}
    terms = "|".join(energy_terms)
    consume(rf"前半段\s*(?:更|偏)?\s*({terms})[\s,，、；;]*后半段\s*(?:更|偏)?\s*({terms})",
            lambda m: assign("energy_sequence", [energy_terms[m[1]], energy_terms[m[2]]]))
    consume(r"(?:只要能播的|只选可播放|只要可播放|只看可播放|可播放的|能播放的|能听的|能播的)",
            lambda m: assign("playable_only", True))
    consume(r"(?:纯音乐|器乐曲?|无人声(?:的歌)?|没有人声的歌)", lambda m: assign("instrumental_only", True))
    consume(r"(?:只挑|只选|只要|只听|挑出|选出|选|挑)?\s*(?:我喜欢|我最喜欢|我点赞)(?:的歌|的)?",
            lambda m: assign("liked_only", True))
    for pattern, mode in (
        (r"(?:重新发现|重温|怀旧|(?:看看\s*)?(?:经典)?老歌|以前收藏的歌|旧收藏)", "old"),
        (r"(?:探索|发现|没怎么听过的歌|少听的歌|换点口味|换一批|新鲜点)", "discover"),
        (r"(?:常听的歌|最爱的歌|最爱|偏爱|收藏优先)", "favorites"),
        (r"(?:随便(?:听听)?|随机)", "random"),
    ):
        consume(pattern, lambda m, mode=mode: assign("mode", mode))
    consume(r"(?:适合|准备|用来|用于|想要|适于|心情|带点|给)\s*(" + _SCENE_WORDS + r")",
            lambda m: assign("scene", canonical_scene(m[1])))
    consume(r"(?:^|(?<=[\x00,，、；;]))\s*(?:上下班|上班|下班)路上听(?=$|[\x00,，。！？?；;])",
            lambda m: assign("scene", "commute"))
    consume(r"(?:^|[\x00\s,，])(?:的)?(" + _SCENE_WORDS + r")(?:歌单|的歌单|的歌|的音乐)?(?=$|[\x00\s,，。])",
            lambda m: assign("scene", canonical_scene(m[1])))

    connectors = r"(?:(?:帮我|给我|生成(?:一个|一张)?|我想听|想听|来点|来些|来|推荐|挑出|选出|找出|选歌|挑|选|找|一些|的歌单|的音乐|的歌|的|歌单|音乐|歌曲|歌|但是|但|并且|以及|和|且)|" + _PUNCT + r"|\x00)*"
    if spec and re.fullmatch(connectors, text):
        return MixSpec.validate(spec).json()

    request_prefix = re.match(r"^" + _REQUEST_PREFIX, text.strip())
    remaining = text.strip()[request_prefix.end():] if request_prefix else text
    remaining = remaining.strip("\x00 \t,，。！？?")
    track_request = "limit" in spec or bool(request_prefix and (
        request_prefix[0].strip() in {"我想听", "想听"} or re.search(r"的(?:歌|音乐)$", remaining)
    ))
    names = []
    if not re.search(r"[「」『』《》,，；;]", original):
        names.append((original, True))
    if remaining and "\x00" not in remaining and remaining != original:
        names.extend((name, False) for name in (remaining, re.sub(r"的(?:歌|音乐)$", "", remaining)))
    names = [(name, whole_request) for name, whole_request in names if name and not re.match(_CONSTRAINT, name)]
    if names:
        tracks = catalog.tracks(conn)
        index = playlist_index()
        for name, whole_request in names:
            field = _catalog_entity(tracks, index, name, tracks_requested=track_request and not whole_request)
            if field:
                if whole_request:
                    spec.clear()
                if field == "playlist":
                    append_playlist("include", "auto", name)
                else:
                    append(field, name)
                return MixSpec.validate(spec).json()
    raise ValueError("选歌请求含未识别的条件，请改写或用 --spec 提交明确规则")


def _catalog_entity(tracks, index, name, *, tracks_requested=False):
    needle = normalize(name)
    matches = {
        field for field, found in (
            ("artists", any(needle == normalize(artist) for track in tracks for artist in track["artists"])),
            ("titles", any(needle == normalize(track["title"]) for track in tracks)),
            ("playlist", needle in index.history),
        ) if found
    }
    if (tracks_requested and matches == {"artists", "playlist"}
            and index.current_ids.isdisjoint(index.history[needle])):
        return "artists"
    if len(matches) > 1:
        raise ValueError("曲库里有多个同名类型，请明确指定歌手、歌名或歌单")
    return next(iter(matches), None)


def _study_playlist(index, cue):
    aliases = {"托福", "toefl"} if normalize(cue) in {"托福", "toefl"} else {normalize(cue)}
    matches = {
        index.resolve(name, "history")[1] for name in index.history
        if any(alias in name for alias in aliases)
    }
    if len(matches) != 1:
        raise ValueError("无法确定对应的历史备考歌单，请用「歌单名」或规则中的 id:ID 指定")
    return "id:" + next(iter(matches))
