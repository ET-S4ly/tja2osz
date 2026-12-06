"""Serialize native osu!taiko maps in the stable-compatible v14 format."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, replace
from fractions import Fraction
from struct import pack, unpack

from .romaji import romanize
from .tja_chart import (
    COURSE_NAMES, COURSE_OD, NOTE_SOUNDS, ChartError, CompiledChart, TimingPoint, number,
)


@dataclass(frozen=True)
class OsuMap:
    filename: str
    data: bytes
    name: str
    counts: Counter[str]
    warnings: list[str]


def decimal(value: float | Fraction) -> str:
    return f"{float(value):.12f}".rstrip("0").rstrip(".")


def timing_rows(chart: CompiledChart) -> dict[int, TimingPoint]:
    """Put timing changes and coincident hits in the same integer millisecond."""
    rows: dict[int, TimingPoint] = {}
    for point in chart.points:
        time = round(point.time)
        previous = rows.get(time)
        if previous and previous.red and not point.red:
            point = replace(point, red=True, omit_barline=previous.omit_barline)
        rows[time] = point
    return dict(sorted(rows.items()))


def timing_lines(rows: dict[int, TimingPoint]) -> list[str]:
    lines = []
    for time, point in rows.items():
        kiai = int(point.kiai)
        if point.red:
            effects = kiai | (8 if point.omit_barline else 0)
            lines.append(f"{time},{decimal(point.beat_length)},{point.meter},1,0,100,1,{effects}")
        if not point.red or point.scroll != 1:
            lines.append(f"{time},{decimal(-100 / point.scroll)},4,1,0,100,0,{kiai}")
    return lines


def roll_length(duration: int, point: TimingPoint) -> str:
    # Taiko uses a single-precision inherited value when calculating the duration.
    inherited = float(decimal(100 / point.scroll))
    inherited_float = unpack("<f", pack("<f", inherited))[0]
    adjusted_beat = float(decimal(point.beat_length)) * inherited_float / 100
    # The game truncates to milliseconds. A sub-ms margin prevents n - epsilon -> n - 1.
    return decimal(100 * (duration + 0.0001) / adjusted_beat)


def add_background(data: bytes, filename: str) -> bytes:
    events = f'\r\n[Events]\r\n0,0,"{filename}",0,0\r\n\r\n[TimingPoints]\r\n'
    return data.replace(b"\r\n[TimingPoints]\r\n", events.encode("ascii"), 1)


def render_osu(
    chart: CompiledChart, audio_name: str, song: dict[str, str], *, variant: int = 1,
) -> OsuMap:
    difficulty = chart.section.difficulty
    assert difficulty is not None
    name = COURSE_NAMES[difficulty]
    if variant > 1:
        name = f"{name} ({variant})"
    od = COURSE_OD[difficulty]
    rows = timing_rows(chart)
    times = list(rows)
    first = round(chart.notes[0].time)
    preview = song.get("DEMOSTART")
    preview_ms = -1 if not preview else max(-1, round(number(preview, "DEMOSTART") * 1000))
    lead_in = 1000 - first if first < 0 else 0
    artist = song.get("ARTIST") or song.get("SUBTITLE", "").removeprefix("--").removeprefix("++").strip() or "Unknown"
    title = song["TITLE"]
    title_latin, title_warning = (song["TITLEEN"], None) if song.get("TITLEEN") else romanize(title)
    artist_latin, artist_warning = (song["ARTISTEN"], None) if song.get("ARTISTEN") else romanize(artist)
    creator = chart.section.headers.get("MAKER") or song.get("MAKER") or "TJA conversion"
    tags = " ".join(filter(None, ("TJA", song.get("GENRE"))))
    lines = [
        "osu file format v14",
        "",
        "[General]",
        f"AudioFilename: {audio_name}",
        f"AudioLeadIn: {lead_in}",
        f"PreviewTime: {preview_ms}",
        "Countdown: 0",
        "SampleSet: Normal",
        "Mode: 1",
        "",
        "[Metadata]",
        f"Title:{title_latin}",
        f"TitleUnicode:{title}",
        f"Artist:{artist_latin}",
        f"ArtistUnicode:{artist}",
        f"Creator:{creator}",
        f"Version:{name}",
        f"Source:{song.get('SOURCE', '')}",
        f"Tags:{tags}",
        "BeatmapID:0",
        "BeatmapSetID:-1",
        "",
        "[Difficulty]",
        "HPDrainRate:5",
        "CircleSize:5",
        f"OverallDifficulty:{od}",
        "ApproachRate:5",
        "SliderMultiplier:1",
        "SliderTickRate:1",
        "",
        "[TimingPoints]",
        *timing_lines(rows),
        "",
        "[HitObjects]",
    ]
    warnings = list(chart.warnings)
    warnings.extend(dict.fromkeys(filter(None, (title_warning, artist_warning))))
    counts: Counter[str] = Counter()
    changed_targets = 0
    tiny_durations = 0
    for note in chart.notes:
        counts[note.code] += 1
        start = round(note.time)
        head = f"256,192,{start}"
        if note.code in NOTE_SOUNDS:
            lines.append(f"{head},1,{NOTE_SOUNDS[note.code]},0:0:0:0:")
            continue
        assert note.end is not None
        end = round(note.end)
        if end <= start:
            end = start + 1
            tiny_durations += 1
        if note.code in ("5", "6"):
            index = max(0, bisect_right(times, start) - 1)
            point = rows[times[index]]
            length = roll_length(end - start, point)
            sound = 4 if note.code == "6" else 0
            lines.append(f"{head},2,{sound},L|356:192,1,{length},"
                         f"{sound}|0,0:0|0:0,0:0:0:0:")
        elif note.code in ("7", "9"):
            if note.target is not None:
                # v14 only stores a spinner's end time. osu! computes the hit requirement.
                rate = (5 + (od - 5) / 2) * 1.65
                required = max(1, int((end - start) * rate / 1000))
                if required != note.target:
                    changed_targets += 1
                lines.append(f"// TJA {note.code} line {note.line}: target {note.target}, "
                             f"osu! target {required}")
            lines.append(f"{head},8,0,{end},0:0:0:0:")
        else:
            raise ChartError(f"第 {note.line} 行：未知的长音类型 {note.code}")
    if changed_targets:
        warnings.append(f"{changed_targets} 个气球的 osu! 击数与原谱不同，见 .osu 中的注释")
    if tiny_durations:
        warnings.append(f"{tiny_durations} 个不足 1 ms 的长音扩展到 1 ms")
    return OsuMap(
        f"{difficulty + 1:02} - {name}.osu", ("\r\n".join(lines) + "\r\n").encode("utf-8"),
        name, counts, warnings,
    )
