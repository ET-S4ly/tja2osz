"""Read single-player TJA charts on the original audio timeline."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from fractions import Fraction
import re


class ChartError(ValueError):
    """A chart cannot be converted without guessing its contents."""


COURSE_NAMES = ("Kantan", "Futsuu", "Muzukashii", "Oni", "Inner Oni")
COURSE_OD = (5, 6, 7, 8, 8)
COURSE_IDS = {
    name: index
    for index, aliases in enumerate((
        ("0", "easy", "kantan", "かんたん", "梅", "简单", "簡單"),
        ("1", "normal", "futsuu", "futsu", "ふつう", "竹", "普通"),
        ("2", "hard", "muzukashii", "むずかしい", "松", "困难", "困難"),
        ("3", "oni", "extreme", "おに", "鬼", "魔王", "表鬼"),
        ("4", "edit", "ura", "uraoni", "inneroni", "oniedit", "裏おに",
         "里鬼", "裏鬼", "里魔王", "裏魔王"),
    ))
    for name in aliases
}
ROUTE_HEADERS = {"N": "BALLOONNOR", "E": "BALLOONEXP", "M": "BALLOONMAS"}
ROUTE_NAMES = {"N": "Normal", "E": "Expert", "M": "Master"}
NOTE_SOUNDS = {"1": 0, "2": 8, "3": 4, "4": 12, "A": 4, "B": 12}
LONG_NOTES = frozenset("5679")
VISUAL_COMMANDS = {
    "#BARLINEON", "#BARLINEOFF", "#BARLINE", "#BMSCROLL", "#HBSCROLL",
    "#DIRECTION", "#JPOSSCROLL", "#SUDDEN", "#SENOTECHANGE", "#LYRIC",
    "#BGAON", "#BGAOFF", "#BGA", "#SECTION", "#LEVELHOLD",
}
HEADER = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)\s*:\s*(.*)$")
COMMAND = re.compile(r"^(#[A-Za-z][A-Za-z0-9_]*)(?:[\s:]+(.*))?$")
COMMENT = re.compile(r"(?<!:)//.*")


@dataclass(frozen=True)
class Token:
    code: str
    line: int
    column: int = 0
    argument: str = ""


@dataclass(frozen=True)
class Section:
    course: str
    player: str
    line: int
    headers: dict[str, str]
    tokens: list[Token]
    warnings: list[str] = field(default_factory=list)

    @property
    def difficulty(self) -> int | None:
        key = re.sub(r"[\s_-]+", "", self.course.casefold())
        return COURSE_IDS.get(key)


@dataclass(frozen=True)
class TimingPoint:
    time: Fraction
    beat_length: Fraction
    meter: int
    scroll: Fraction
    kiai: bool
    red: bool
    omit_barline: bool = False


@dataclass(frozen=True)
class Note:
    code: str
    time: Fraction
    line: int
    end: Fraction | None = None
    target: int | None = None


@dataclass
class CompiledChart:
    section: Section
    notes: list[Note] = field(default_factory=list)
    points: list[TimingPoint] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def decode_tja(raw: bytes, encoding: str | None) -> str:
    if encoding:
        return raw.decode(encoding).lstrip("\ufeff")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for codec in ("utf-8-sig", "cp932", "gb18030"):
        try:
            return raw.decode(codec)
        except UnicodeDecodeError:
            continue
    raise ChartError("无法解码 TJA，请用 --encoding 指定谱面编码")


def read_sections(text: str, *, recover: bool = False) -> list[Section]:
    common: dict[str, str] = {}
    course_headers: dict[str, str] = {}
    next_headers: dict[str, str] = {}
    course = "Oni"
    explicit_course = False
    has_section = False
    sections: list[Section] = []
    active: Section | None = None
    for number, original in enumerate(text.splitlines(), 1):
        line = COMMENT.sub("", original).strip()
        if not line:
            continue
        if recover and active is not None and line.startswith("#") and line.endswith("\x81@"):
            line = line.removesuffix("\x81@").rstrip()
            active.warnings.append(f"第 {number} 行：清除指令行尾错误编码的全角空格")
        command = COMMAND.fullmatch(line)
        if command:
            code = command[1].upper()
            argument = (command[2] or "").strip()
            if code == "#START":
                if active is not None:
                    raise ChartError(f"第 {number} 行：#START 前缺少 #END")
                player = argument.upper()
                if player not in ("", "P1", "P2"):
                    raise ChartError(f"第 {number} 行：无法识别 #START {argument}")
                headers = common | course_headers | next_headers
                if not player and headers.get("STYLE", "").casefold() in ("2", "double", "couple"):
                    player = "P1"
                active = Section(course, player, number, headers, [])
                next_headers.clear()
                has_section = True
            elif code == "#END":
                if active is None:
                    raise ChartError(f"第 {number} 行：#END 前缺少 #START")
                sections.append(active)
                active = None
            elif active is not None:
                active.tokens.append(Token(code, number, argument=argument))
            continue

        header = HEADER.fullmatch(line)
        if active is not None:
            for column, symbol in enumerate(line.upper(), 1):
                if symbol.isspace():
                    continue
                if symbol not in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ,":
                    raise ChartError(f"第 {number} 行：谱面内无法识别 {symbol!r}")
                active.tokens.append(Token(symbol, number, column))
        elif header:
            key, value = header[1].upper(), header[2].strip()
            if key == "COURSE":
                course = value
                explicit_course = True
                has_section = False
                course_headers.clear()
                next_headers.clear()
            elif has_section:
                next_headers[key] = value
            elif explicit_course:
                course_headers[key] = value
            else:
                common[key] = value
    if active is not None:
        if not recover or not active.tokens or active.tokens[-1].code != ",":
            raise ChartError(f"第 {active.line} 行：#START 缺少对应的 #END")
        active.warnings.append(f"第 {active.line} 行：缺少 #END，在文件末尾结束谱面")
        sections.append(active)
    if not sections:
        raise ChartError("未发现 #START … #END 谱面")
    return sections


def number(value: str, label: str, *, positive: bool = False, nonzero: bool = False) -> Fraction:
    try:
        result = Fraction(value.strip())
    except (ValueError, ZeroDivisionError) as exc:
        raise ChartError(f"{label} 的数值无效：{value!r}") from exc
    if positive and result <= 0:
        raise ChartError(f"{label} 必须大于零")
    if nonzero and not result:
        raise ChartError(f"{label} 不能为零")
    return result


def select_route(tokens: list[Token], route: str, warnings: list[str]) -> list[tuple[Token, str]]:
    selected: list[tuple[Token, str]] = []
    candidates: dict[str, list[tuple[Token, str]]] | None = None
    branch_line = 0
    current_route = ""
    branches = 0

    def finish_branch() -> None:
        if not candidates:
            return
        pick = next(key for key in (route, "M", "E", "N") if key in candidates)
        if pick != route:
            warnings.append(f"第 {branch_line} 行：缺少 {route} 分支，采用 {pick}")
        selected.extend(candidates[pick])

    for token in tokens:
        if token.code == "#BRANCHSTART":
            finish_branch()
            candidates = {}
            branch_line = token.line
            current_route = ""
            branches += 1
        elif token.code in ("#N", "#E", "#M"):
            if candidates is None:
                raise ChartError(f"第 {token.line} 行：{token.code} 之前缺少 #BRANCHSTART")
            current_route = token.code[1:]
            if current_route in candidates:
                raise ChartError(f"第 {token.line} 行：同一分支块重复定义 {token.code}")
            candidates[current_route] = []
        elif token.code == "#BRANCHEND":
            finish_branch()
            candidates = None
            current_route = ""
        elif current_route:
            candidates[current_route].append((token, current_route))
        else:
            selected.append((token, ""))
    finish_branch()
    if branches:
        warnings.append(f"{branches} 处分支按固定路线 {route} ({ROUTE_NAMES[route]}) 导出")
    return selected


def normalize_kusudama(tokens: list[Token]) -> list[Token]:
    """Support both 9...9 and 9...9...8 encodings of one kusudama."""
    result = list(tokens)
    markers: list[int] = []

    def finish(explicit_end: bool) -> None:
        # A repeated 9 before an explicit 8 is an intermediate marker.
        # With no 8, the second 9 of each pair is the end.
        for index in markers[1::1 if explicit_end else 2]:
            result[index] = replace(tokens[index], code="0" if explicit_end else "8")
        markers.clear()

    for index, token in enumerate(tokens):
        if token.code == "9":
            markers.append(index)
        elif token.code in ("5", "6", "7", "8", "#BRANCHSTART", "#N", "#E", "#M", "#BRANCHEND"):
            finish(token.code == "8")
        elif token.code in NOTE_SOUNDS and len(markers) >= 2:
            finish(False)
    finish(False)
    return result


def balloon_targets(
    section: Section, chosen: list[Token], route_for: dict[Token, str], warnings: list[str],
    repaired: bool,
) -> dict[Token, int]:
    keys = ("BALLOON", *ROUTE_HEADERS.values())
    values: dict[str, list[int]] = {}
    for key in keys:
        raw = section.headers.get(key, "")
        for value in raw.rstrip(",").split(",") if raw.rstrip(",").strip() else ():
            target = number(value, key)
            if target.denominator != 1 or target < 0:
                raise ChartError(f"{key} 的击数必须是非负整数：{value!r}")
            values.setdefault(key, []).append(int(target))

    path_starts = [token for token in chosen if token.code in ("7", "9")]
    if repaired and not any(token.code == "#BRANCHSTART" for token in section.tokens):
        all_starts = path_starts
    else:
        all_starts = [token for token in normalize_kusudama(section.tokens) if token.code in ("7", "9")]
    common = values.get("BALLOON", [])
    # Some charts list every branch in BALLOON, others only the played path.
    if len(common) == len(path_starts) and len(path_starts) != len(all_starts):
        common_tokens = path_starts
    elif values.keys() & set(ROUTE_HEADERS.values()) and len(common) == sum(
        not route_for[token] for token in path_starts
    ):
        common_tokens = [token for token in path_starts if not route_for[token]]
    else:
        common_tokens = all_starts
    targets = dict(zip(common_tokens, common))
    for route, key in ROUTE_HEADERS.items():
        if key in values:
            route_tokens = [token for token in path_starts if route_for[token] == route]
            targets.update(zip(route_tokens, values[key]))
    missing = sum(token not in targets for token in path_starts)
    if missing:
        warnings.append(f"{missing} 个气球缺少源击数，保留起止时间")
    return targets


def suppress_repeated_roll_heads(tokens: list[Token], warnings: list[str]) -> list[Token]:
    result = []
    rolling = False
    for token in tokens:
        if token.code in LONG_NOTES:
            if rolling:
                warnings.append(f"第 {token.line} 行：忽略未结束长音内重复的起点 {token.code}")
                token = replace(token, code="0")
            rolling = True
        elif token.code == "8" or token.code in NOTE_SOUNDS:
            rolling = False
        result.append(token)
    return result


class Timeline:
    def __init__(
        self, chart: CompiledChart, start: Fraction, bpm: Fraction, keep_scroll: bool, repair_rolls: bool,
    ):
        self.chart = chart
        self.time = start
        self.beat_length = 60000 / bpm
        self.measure_beats = Fraction(4)
        self.scroll = Fraction(1)
        self.kiai = False
        self.keep_scroll = keep_scroll
        self.repair_rolls = repair_rolls
        self.ignored: Counter[str] = Counter()
        self.long_start: tuple[Token, Fraction] | None = None
        self.targets: dict[Token, int] = {}
        self.red_pending = True
        self.effects_pending = False
        if keep_scroll and chart.section.headers.get("HEADSCROLL"):
            self.set_scroll(chart.section.headers["HEADSCROLL"], "HEADSCROLL")

    def set_scroll(self, value: str, label: str) -> None:
        try:
            scroll = number(value, label)
            if not Fraction(1, 100) <= scroll <= 10:
                raise ChartError(label)
        except ChartError:
            self.chart.warnings.append(f"{label} {value!r} 超出 osu!taiko 可用滚速，沿用当前倍率")
            return
        if scroll != self.scroll:
            self.scroll = scroll
            self.effects_pending = True

    def command(self, token: Token) -> None:
        code, value = token.code, token.argument
        label = f"第 {token.line} 行 {code}"
        if code == "#BPMCHANGE":
            self.beat_length = 60000 / number(value, label, nonzero=True)
            self.red_pending = True
        elif code == "#MEASURE":
            self.measure_beats = 4 * number(re.sub(r"\s+", "", value), label)
            self.red_pending = True
            if self.measure_beats.denominator != 1:
                self.ignored["非整拍小节的 osu! 小节线经近似"] += 1
        elif code == "#DELAY":
            self.time += number(value, label) * 1000
            self.red_pending = True
        elif code in ("#GOGOSTART", "#GOGOEND"):
            self.kiai = code == "#GOGOSTART"
            self.effects_pending = True
        elif code == "#SCROLL":
            if self.keep_scroll:
                self.set_scroll(value, label)
        elif code in ("#NEXTSONG", "#STOP", "#BPM", "#OFFSET", "#ENDMEASURE"):
            raise ChartError(f"{label} 是未支持的时间轴指令")
        elif code not in VISUAL_COMMANDS:
            self.ignored[f"未映射指令 {code}"] += 1

    def commit_point(self, *, at_barline: bool) -> None:
        if not (self.red_pending or self.effects_pending):
            return
        self.chart.points.append(TimingPoint(
            # The TJA clock uses signed divisions. osu! timing points need positive values.
            self.time, abs(self.beat_length), max(1, round(abs(self.measure_beats))),
            self.scroll, self.kiai, self.red_pending, self.red_pending and not at_barline,
        ))
        self.red_pending = self.effects_pending = False

    def finish_roll(self) -> None:
        assert self.long_start is not None
        start, time = self.long_start
        if self.time <= time:
            raise ChartError(f"第 {start.line} 行：长音时长必须大于零")
        self.chart.notes.append(Note(start.code, time, start.line, self.time, self.targets.get(start)))
        self.long_start = None

    def note(self, token: Token) -> None:
        code = token.code
        if code in NOTE_SOUNDS:
            if self.repair_rolls and self.long_start is not None:
                self.chart.warnings.append(f"第 {token.line} 行：以普通音符结束上一长音")
                self.finish_roll()
            self.chart.notes.append(Note(code, self.time, token.line))
        elif code == "8":
            if self.long_start is None:
                if not self.repair_rolls:
                    raise ChartError(f"第 {token.line} 行：遇到缺少起点的长音结束符 8")
                self.chart.warnings.append(f"第 {token.line} 行：孤立的长音结束符按空格处理")
                return
            self.finish_roll()
        elif code in LONG_NOTES:
            if self.long_start:
                raise ChartError(f"第 {token.line} 行：上一长音缺少结束符")
            self.long_start = (token, self.time)
        elif code in ("C", "F", "G"):
            self.ignored[f"osu!taiko 无对应物件的扩展音符 {code}"] += 1
        elif code != "0":
            raise ChartError(f"第 {token.line} 行：不支持音符 {code!r}")

    def measure(self, tokens: list[Token], *, advance_empty: bool) -> None:
        slots = sum(not token.code.startswith("#") for token in tokens)
        slot = 0
        for token in tokens:
            if token.code.startswith("#"):
                self.command(token)
                continue
            self.commit_point(at_barline=slot == 0)
            self.note(token)
            self.time += self.beat_length * self.measure_beats / slots
            slot += 1
        self.commit_point(at_barline=True)
        if not slots and advance_empty:
            self.time += self.beat_length * self.measure_beats


def compile_chart(
    section: Section, route: str = "M", offset_ms: Fraction = Fraction(0), keep_scroll: bool = False,
    *, repair_rolls: bool = False,
) -> CompiledChart:
    chart = CompiledChart(section, warnings=list(section.warnings))
    offset = number(section.headers.get("OFFSET", "0"), "OFFSET")
    bpm = number(section.headers.get("BPM", "120"), "BPM", nonzero=True)
    timeline = Timeline(chart, offset_ms - offset * 1000, bpm, keep_scroll, repair_rolls)
    selected = select_route(section.tokens, route, chart.warnings)
    tokens = normalize_kusudama([token for token, _ in selected])
    if repair_rolls:
        tokens = suppress_repeated_roll_heads(tokens, chart.warnings)
    timeline.targets = balloon_targets(section, tokens, dict(selected), chart.warnings, repair_rolls)
    measure: list[Token] = []
    for token in tokens:
        if token.code == ",":
            timeline.measure(measure, advance_empty=True)
            measure.clear()
        else:
            measure.append(token)
    if measure:
        if any(not token.code.startswith("#") for token in measure):
            chart.warnings.append("最后一小节省略了逗号，按完整小节处理")
        timeline.measure(measure, advance_empty=False)
    if timeline.long_start:
        token, _ = timeline.long_start
        if not repair_rolls:
            raise ChartError(f"第 {token.line} 行：长音缺少结束符")
        timeline.finish_roll()
        chart.warnings.append(f"第 {token.line} 行：以谱面末尾结束长音")
    if not chart.notes:
        raise ChartError("所选路线没有可转换的音符")
    # Roll heads enter the list when their tails are read.
    chart.notes.sort(key=lambda note: (note.time, note.line))
    chart.warnings.extend(f"{message}（{count} 次）" for message, count in timeline.ignored.items())
    return chart
