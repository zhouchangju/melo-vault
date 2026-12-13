"""Validated rules for dynamic mixes and the local Chinese request grammar."""

import re
import secrets
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, fields

from . import catalog


class UnrecognizedSearchText(ValueError):
    """No mix rule or exact entity recognized in a plain text request."""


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
    "sad": ("sad", "伤感", "忧伤", "难过"),
    "happy": ("happy", "开心", "轻快", "快乐"),
    "commute": ("commute", "通勤", "开车", "在路上", "上下班路上", "上班路上", "下班路上"),
    "singing": ("singing", "唱歌", "跟唱", "ktv", "karaoke"),
    "night_drive": ("night_drive", "晚上开车", "夜晚开车", "夜间开车", "夜间驾驶", "夜间驾车", "夜驾"),
}
_SCENE_ALIASES = {name: scene for scene, names in SCENES.items() for name in names}
ENERGY_LABELS = {"energizing": "提神", "steady": "平稳"}
NO_RECORDING_YEARS = "曲库缺少可靠的发行年份，无法按年代筛选。可指定已知的年代歌单或分类「标签」"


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
    prefer_familiar: bool = False
    energy_sequence: tuple[str, ...] = ()
    limit: int = 20
    scene: str = ""
    exclude_recent_days: int = 0
    year_from: int | None = None
    year_to: int | None = None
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
        for name in ("year_from", "year_to"):
            value = getattr(spec, name)
            if value is not None and (
                type(value) is not int or not 1 <= value <= catalog.MAX_RECORDING_YEAR
            ):
                raise ValueError(f"{name}需要 1 至 {catalog.MAX_RECORDING_YEAR} 的整数")
        if spec.year_from is not None and spec.year_to is not None and spec.year_from > spec.year_to:
            raise ValueError("year_from 不能晚于 year_to")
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
_REQUEST_PREFIX = (
    r"(?:我想听|想听|帮我\s*(?:找(?:出)?|选(?:出)?|挑(?:出)?|推荐|播放)|"
    r"给我(?:来|找|选|推荐)?|播放|推荐|找(?:出)?|来)\s*(?:一些|几曲|一份)?\s*"
)
_TRACK_SUFFIX = r"的(?:歌曲|音乐|歌)$"
_NEGATIVE = r"(?:不要|别(?:太)?|排除|避开|拒绝|不含|去掉|跳过)"
_NEGATED_CLAUSE = re.compile(rf"^(?:尽量\s*)?(?:{_NEGATIVE}|没放进|没加入|不在|不重复)")
_NEGATION_JOIN = re.compile(r"\s*(?:的?(?:歌曲|歌单|音乐|歌)\s*)?(?:和|或|以及|、(?!\s*但))")
_CONSTRAINT = re.compile(rf"^(?:(?:尽量|但是?)\s*)?(?:{_NEGATIVE}|必须|只能|只要|不在)")
_RULE_SYNTAX = re.compile(
    r'[「」『』《》“”"]'
    r"|(?:不要|别太|排除|避开|拒绝|不含|去掉|跳过|没放进|没加入|不重复|"
    r"必须|只能|只要|只听|只选|只看|只播放|尽量)"
    r"|(?:^|[\s,。！？?、;])(?:我想听|想听|帮我|给我|播放|推荐|来点|来些|"
    r"适合|参考|优先|不在)"
    r"|(?:^|[\s,。！？?、;])(?:歌手|歌名|专辑|流派|风格|标签|分类|歌单)(?=\s|[:=]|$)"
)
_CONNECTORS = re.compile(
    r"(?:(?:帮我|给我|生成(?:一个|一张)?|我想听|想听|播放|来点|来些|来|推荐|"
    r"挑出|选出|找出|选歌|挑|选|找|一些|一份|的歌单|的音乐|的歌|的|歌单|歌曲|音乐|歌|"
    r"但是|但|并且|以及|和|且)|" + _PUNCT + r"|\x00)*"
)
_SAD_LABELS = ("伤感", "忧伤", "难过", "sad")
_RECENCY_UNITS = {"天": 1, "日": 1, "周": 7, "星期": 7, "月": 30, "年": 365}
_RECENCY_WINDOW = rf"(?:(半年)|({_NUM})\s*(?:个)?\s*({'|'.join(_RECENCY_UNITS)}))?"
_ERA = (
    r"(?<![0-9])(?:"
    r"(?P<first>[0-9]{4})\s*年?\s*(?:到|至|[-–—~])\s*(?P<last>[0-9]{4})\s*年"
    r"|(?P<around>[0-9]{4})\s*年?\s*前后"
    r"|(?P<decade>[0-9]{4}|[0-9]{2})\s*年代"
    r"|(?P<exact>[0-9]{4})\s*年)"
)
_FAMILIAR = r"(?:旋律|曲调)\s*熟悉|熟悉的(?:旋律|曲调)"


def _era_bounds(match):
    if match["first"]:
        return int(match["first"]), int(match["last"])
    if match["around"]:
        year = int(match["around"])
        if year == 0:
            raise ValueError("年份需要正整数")
        return max(1, year - 2), min(catalog.MAX_RECORDING_YEAR, year + 2)
    if match["decade"]:
        decade = int(match["decade"])
        if decade % 10:
            raise ValueError("年代请写成 90 年代或 2000 年代等整十年")
        if len(match["decade"]) == 2:
            decade += 2000 if decade < 30 else 1900
        return decade, decade + 9
    year = int(match["exact"])
    return year, year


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


def parse(conn, text: str, *, tracks=None) -> dict:
    """Translate the supported Chinese clauses into the same JSON rules as --spec."""
    text = unicodedata.normalize("NFKC", require_text(text, "选歌请求", maximum=1000))
    original = text
    spec = {}
    playlists = None

    def catalog_tracks():
        nonlocal tracks
        if tracks is None:
            tracks = catalog.tracks(conn)
        return tracks

    def consume(pattern, accept):
        nonlocal text

        def replace(match):
            if _NEGATED_CLAUSE.match(match[0].lstrip()) and _NEGATION_JOIN.match(text, match.end()):
                raise ValueError("排除条件请用逗号分开，并逐项写明要排除的内容")
            accept(match)
            return "\x00"

        text = re.sub(pattern, replace, text, flags=re.IGNORECASE)

    def append(field, value):
        spec.setdefault(field, []).append(value)

    def assign(field, value):
        if field in spec and spec[field] != value:
            raise ValueError("请求里有冲突的条件，请分别选歌或使用 --spec")
        spec[field] = value

    def finish():
        for field in ("current", "history", "titles", "albums", "artists", "genres", "tags", "labels"):
            included = spec.get(f"include_{field}", spec.get(field, ()))
            excluded = spec.get(f"exclude_{field}", ())
            if set(map(normalize, included)) & set(map(normalize, excluded)):
                raise ValueError("请求里有同时包含和排除的条件，请分别选歌")
        if spec.get("scene") == "sad" and set(_SAD_LABELS).intersection(
            map(normalize, spec.get("exclude_labels", ()))
        ):
            raise ValueError("请求里同时要求伤感和排除伤感，请选择其一")
        if spec.get("liked_only") is False:
            raise ValueError("暂不支持排除全部喜欢的歌，请指定要排除的歌单")
        validated = MixSpec.validate(spec)
        if (validated.year_from is not None or validated.year_to is not None) and not any(
            track["year"] is not None for track in catalog_tracks()
        ):
            raise ValueError(NO_RECORDING_YEARS)
        return validated.json()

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

    def relaxed_commute(_match):
        assign("scene", "commute")
        assign("prefer_steady", True)

    consume(r"^通勤(?:时|的时候)?(?:想)?听(?:一?点|些)轻松的(?:歌曲|音乐|歌)?(?=\s*(?:$|[,，。！？?、；;]))",
            relaxed_commute)

    def relax_request(match):
        assign("scene", "relax")
        count = match["count"]
        if count is not None:
            assign("limit", 5 if count == "几" else _number(count))
        if match["instrumental"]:
            assign("instrumental_only", True)

    consume(
        rf"^(?:来\s*(?:(?P<count>几|{_NUM})\s*首|点)|(?:我)?想听\s*点?|放\s*点)\s*"
        r"(?:轻松|放松)的(?:(?P<instrumental>纯音乐)|歌曲|音乐|歌)?(?=\s*(?:$|[,，。！？?、；;]))",
        relax_request,
    )
    consume(r"(?:参考|优先)(?:从)?\s*(?:" + _OLD + r")?\s*" + _LIST_SCOPE + _LIST,
            lambda m: append_playlist("prefer", "history", m[1]))
    consume(r"(?:参考|优先)(?:从)?\s*(?:备考\s*)?(?:以前|过去|曾经)\s*(?:的?\s*(?:备考|准备)\s*)?"
            r"(?!的|时|期间)([a-z0-9\u4e00-\u9fff][a-z0-9 \u4e00-\u9fff]{0,39}?)"
            r"\s*(?:备考)?\s*(?:时|期间)?\s*的?\s*(?:收藏|收集|保存)(?:的歌)?",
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
        consume(rf"({_NEGATIVE})?\s*" + label + r"\s*[:=]?\s*" + _LIST,
                lambda m, field=field: append("exclude_" + field if m[1] else field, m[2]))
    consume(rf"({_NEGATIVE})?\s*《([^》]+)》",
            lambda m: append("exclude_titles" if m[1] else "titles", m[2]))

    def exclude_recent(match):
        half_year, amount, unit = match.groups()
        if half_year:
            days = 180
        else:
            days = _number(amount) * _RECENCY_UNITS[unit] if amount else 7
        if days == 0:
            raise ValueError("排除最近播放需要大于零的时间范围")
        assign("exclude_recent_days", days)

    recent = rf"(?:最近|近|过去)\s*{_RECENCY_WINDOW}\s*(?:内)?\s*"
    played = r"(?:听过|播放过|播过)的?"
    consume(rf"(?:尽量\s*)?(?:{_NEGATIVE}|不重复)\s*{recent}{played}", exclude_recent)
    consume(rf"{recent}(?:没(?:有)?|未){played}", exclude_recent)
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
    consume(r"(?:(?:只(?:要|选|看|听|播放))\s*)?(?:可播放|能播放|能听|能播)(?:\s*的|(?=$|[\x00\s,，。！？?；;]))",
            lambda m: assign("playable_only", True))
    consume(r"(?:纯音乐|器乐曲?|无人声(?:的歌)?|没有人声的歌)", lambda m: assign("instrumental_only", True))
    consume(rf"({_NEGATIVE}\s*)?(?:(?:只挑|只选|只要|只听|挑出|选出|选择|选|挑|听)\s*)?"
            r"(?:我最喜欢|我喜欢|我点赞)(?:的歌曲|的歌|的)?",
            lambda m: assign("liked_only", not m[1]))

    consume(r"换一批", lambda m: spec.setdefault("seed", secrets.token_hex(16)))
    consume(r"(?:^|(?<=[\x00,，、；;]))\s*(?:(?:今天|今晚|现在)\s*)?"
            r"(?:我)?(?:想听|听)\s*(?:一?点|些)?\s*(?:什么|啥)(?=$|[\x00,，。！？?；;])",
            lambda m: assign("mode", "balanced"))
    for pattern, mode in (
        (r"(?:重新发现|重温|怀旧|(?:看看\s*)?(?:经典)?老歌|以前收藏的歌|旧收藏)", "old"),
        (r"(?:探索|发现|没怎么听过的歌|少听的歌|换点口味|新鲜点)", "discover"),
        (r"(?:常听的歌|最爱的歌|最爱|偏爱|收藏优先)", "favorites"),
        (r"(?:随便(?:听听)?|随机)", "random"),
    ):
        consume(pattern, lambda m, mode=mode: assign("mode", mode))
    if "seed" in spec:
        spec.setdefault("mode", "random")
    consume(rf"({_NEGATIVE})\s*(?:有点|太)?\s*(?:伤感|忧伤|难过)(?=$|[\x00\s,，。！？?；;的歌音但且])",
            lambda m: spec.setdefault("exclude_labels", []).extend(_SAD_LABELS))
    consume(r"华语(?=(?:歌曲|音乐|歌)(?:单)?(?:$|[\x00\s,，。！？?；;]))",
            lambda m: append("labels", "华语"))
    consume(r"(?:适合\s*)?(?:我\s*)?(?:自己\s*)?(?:能|可以)\s*(?:跟着)?唱(?=的歌)",
            lambda m: assign("scene", "singing"))
    consume(r"(?:适合\s*(?:准备\s*)?|准备|用来|用于|想要|适于|心情|带点|给)\s*("
            + _SCENE_WORDS + r"|工作|上班)(?:时(?:候)?)?(?:听(?=的|[\x00\W]|$))?",
            lambda m: assign("scene", "focus" if m[1] in {"工作", "上班"} else canonical_scene(m[1])))
    consume(r"(?:^|(?<=[\x00,，、；;]))\s*(?:上下班|上班|下班)路上听(?=$|[\x00,，。！？?；;])",
            lambda m: assign("scene", "commute"))
    consume(r"(?:^|[\x00\s,，])(?:的)?(" + _SCENE_WORDS + r")(?:歌单|的歌单|的歌|的音乐)?(?=$|[\x00\s,，。])",
            lambda m: assign("scene", canonical_scene(m[1])))

    def release_era(match):
        first, last = _era_bounds(match)
        assign("year_from", first)
        assign("year_to", last)

    consume(_ERA, release_era)
    consume(_FAMILIAR, lambda m: assign("prefer_familiar", True))
    if spec and _CONNECTORS.fullmatch(text):
        return finish()

    clauses = [
        clause.strip() for clause in re.split(r"[\x00,，。！？?、；;]+", text)
        if not _CONNECTORS.fullmatch(clause)
    ]
    names = []
    if not re.search(r'[「」『』《》“”",，；;]', original):
        names.append((original, False, True))
    if len(clauses) == 1:
        clause = clauses[0]
        if spec:
            clause = re.sub(r"^(?:的|但是?|并且|以及|且)\s*|\s*(?:但是?|并且|以及|且)$", "", clause)
        prefix = re.match(_REQUEST_PREFIX, clause)
        name = clause[prefix.end():] if prefix else clause
        spoken_request = (
            bool(re.match(_REQUEST_PREFIX, original)) or "limit" in spec
            or bool(re.search(_TRACK_SUFFIX, name))
        )
        names.extend((candidate, spoken_request, False) for candidate in (
            name, re.sub(_TRACK_SUFFIX, "", name).strip(),
        ) if candidate != original)
    names = [(name, tracks_requested, whole_request) for name, tracks_requested, whole_request in names
             if name and not _CONSTRAINT.match(name)]
    if names:
        index = playlist_index()
        for name, tracks_requested, whole_request in names:
            field = _catalog_entity(catalog_tracks(), index, name, tracks_requested=tracks_requested)
            if field:
                if whole_request:
                    spec.clear()
                if field == "playlist":
                    append_playlist("include", "auto", name)
                else:
                    append(field, name)
                return finish()
    message = "选歌请求含未识别的条件，请改写或用 --spec 提交明确规则"
    if spec or _RULE_SYNTAX.search(original) or any(_CONSTRAINT.match(clause) for clause in clauses):
        raise ValueError(message)
    raise UnrecognizedSearchText(message)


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
    subject_patterns = [
        rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])" if alias.isascii() else re.escape(alias)
        for alias in aliases
    ]
    matches = {
        index.resolve(name, "history")[1] for name in index.history
        if any(re.search(pattern, name) for pattern in subject_patterns)
    }
    if len(matches) != 1:
        raise ValueError("无法确定对应的历史备考歌单，请用「歌单名」或规则中的 id:ID 指定")
    return "id:" + next(iter(matches))
