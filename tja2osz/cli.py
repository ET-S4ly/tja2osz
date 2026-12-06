"""Convert ZIP archives containing TJA and music into osu!taiko .osz beatmap sets."""

from __future__ import annotations

import argparse
from codecs import lookup
from collections.abc import Iterator
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import cycle, islice
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
from shutil import copyfileobj
import sys
from tempfile import NamedTemporaryFile
from unicodedata import normalize
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo
from zlib import error as CompressionError

from . import __version__
from .backgrounds import (
    IMAGE_SUFFIXES, MAX_PICTURE_BYTES, Background, GalleryItem, commons_gallery, local_gallery, make_background,
)
from .osu_taiko import OsuMap, add_background, render_osu
from .tja_chart import COURSE_NAMES, ChartError, Section, compile_chart, decode_tja, number, read_sections


AUDIO_SUFFIXES = {".ogg", ".mp3"}
PLAYER_PRIORITY = {"": 0, "P1": 1, "P2": 2}
ROUTES = {"master": "M", "expert": "E", "normal": "N"}
OUTPUT_DIRECTORY = "osz_output"
CONVERSION_ERRORS = (ChartError, BadZipFile, UnicodeError, OSError, RuntimeError, CompressionError)


class MissingMemberError(ChartError):
    pass


@dataclass
class Song:
    audio: ZipInfo
    metadata: dict[str, str]
    sections: dict[int, list[tuple[ZipInfo, Section]]] = field(default_factory=dict)
    background: ZipInfo | None = None
    audio_archive: Path | None = None


def name_key(name: str) -> str:
    return normalize("NFC", name).casefold()


def zip_path(name: str) -> str:
    return posixpath.normpath(name.replace("\\", "/"))


def zip_names(info: ZipInfo) -> list[str]:
    names = list(dict.fromkeys(zip_path(name) for name in (info.filename, info.orig_filename)))
    if not info.flag_bits & 0x800:
        raw = info.orig_filename.encode("cp437")
        for encoding in ("utf-8", "cp932", "gb18030"):
            try:
                alternative = zip_path(raw.decode(encoding))
            except UnicodeDecodeError:
                continue
            if alternative not in names:
                names.append(alternative)
    return names


class ArchiveIndex:
    def __init__(self, archive: ZipFile):
        self.paths: dict[str, set[ZipInfo]] = {}
        self.basenames: dict[str, set[ZipInfo]] = {}
        self.charts: list[ZipInfo] = []
        self.audio_by_folder: dict[str, list[ZipInfo]] = {}
        for member in archive.infolist():
            names = zip_names(member)
            path = PurePosixPath(names[0])
            if (member.is_dir() or not path.parts or path.is_absolute() or path.parts[0] == ".."
                    or "__MACOSX" in path.parts or path.name.startswith("._")):
                continue
            if path.suffix.casefold() == ".tja":
                self.charts.append(member)
            elif path.suffix.casefold() in AUDIO_SUFFIXES and member.file_size:
                self.audio_by_folder.setdefault(name_key(str(path.parent)), []).append(member)
            for name in names:
                self.paths.setdefault(name_key(name), set()).add(member)
                self.basenames.setdefault(name_key(posixpath.basename(name)), set()).add(member)

    def find_audio(self, chart: ZipInfo, wave: str) -> ZipInfo:
        if not wave.strip():
            raise ChartError("缺少 WAVE 音频路径")
        if PurePosixPath(wave.strip().strip('"')).suffix.casefold() not in AUDIO_SUFFIXES:
            raise ChartError(f"不支持 WAVE 音频格式：{wave}（使用 Ogg Vorbis 或 MP3）")
        return self.find_member(chart, wave, "WAVE")

    def find_companion_audio(self, chart: ZipInfo, wave: str) -> ZipInfo | None:
        requested = PurePosixPath(wave.strip().strip('"').replace("\\", "/"))
        if len(requested.parts) != 1:
            return None
        folder = name_key(posixpath.dirname(zip_path(chart.filename)) or ".")
        candidates = [
            member for member in self.audio_by_folder.get(folder, ())
            if PurePosixPath(member.filename).suffix.casefold() == requested.suffix.casefold()
        ]
        if len(candidates) != 1:
            return None
        stem = name_key(requested.stem)
        member = candidates[0]
        for name in zip_names(member):
            alternate = name_key(PurePosixPath(name).stem)
            if stem.startswith(alternate + " ") or SequenceMatcher(None, stem, alternate).ratio() >= 0.8:
                return member
        return None

    def find_member(self, chart: ZipInfo, target: str, field: str) -> ZipInfo:
        path = target.strip().strip('"').replace("\\", "/")
        if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
            raise ChartError(f"{field} 必须指向 ZIP 内的相对路径：{path}")
        local = {
            name_key(zip_path(posixpath.join(posixpath.dirname(name), path)))
            for name in zip_names(chart)
        }
        local = {name for name in local if name != ".." and not name.startswith("../")}
        relative = zip_path(path)
        matches = set().union(*(self.paths.get(name, set()) for name in local))
        if not matches and relative != ".." and not relative.startswith("../"):
            matches = self.paths.get(name_key(relative), set())
        if not matches and "/" not in path:
            matches = self.basenames.get(name_key(path), set())
        if len(matches) > 1:
            raise ChartError(f"{field} 有多个候选文件：{path}")
        if not matches:
            raise MissingMemberError(f"ZIP 中找不到 {field}：{path}")
        member = next(iter(matches))
        if not member.file_size:
            raise ChartError(f"{field} 文件为空：{path}")
        return member


def find_batch_audio(archives: list[Path], wave: str) -> tuple[Path, ZipInfo] | None:
    filename = PurePosixPath(wave.strip().strip('"').replace("\\", "/"))
    if len(filename.parts) != 1:
        return None
    key = name_key(filename.name)
    matches: dict[tuple[int, int], tuple[Path, ZipInfo]] = {}
    for path in archives:
        try:
            with ZipFile(path) as archive:
                for member in archive.infolist():
                    if member.is_dir() or not member.file_size:
                        continue
                    if PurePosixPath(member.filename).suffix.casefold() != filename.suffix.casefold():
                        continue
                    if any(name_key(PurePosixPath(name).name) == key for name in zip_names(member)):
                        matches.setdefault((member.CRC, member.file_size), (path, member))
        except CONVERSION_ERRORS:
            continue
    return next(iter(matches.values())) if len(matches) == 1 else None


def load_songs(
    archive: ZipFile, encoding: str | None, *, recover: bool = False, other_archives: list[Path] | None = None,
) -> tuple[list[Song], list[str], list[str]]:
    index = ArchiveIndex(archive)
    warnings: dict[str, None] = {}
    errors = []
    songs: dict[tuple[Path | None, ZipInfo, str], Song] = {}

    @lru_cache(maxsize=None)
    def other_audio(wave: str) -> tuple[Path, ZipInfo] | None:
        return find_batch_audio(other_archives or [], wave)

    for member in index.charts:
        try:
            sections = read_sections(decode_tja(archive.read(member), encoding), recover=recover)
        except CONVERSION_ERRORS as exc:
            errors.append(f"{member.filename}：{exc}")
            continue
        for section in sections:
            difficulty = section.difficulty
            if difficulty is None:
                warnings[f"{member.filename}:{section.line} 跳过 COURSE:{section.course}"] = None
                continue
            wave = section.headers.get("WAVE", "")
            audio_archive = None
            try:
                try:
                    audio = index.find_audio(member, wave)
                except MissingMemberError:
                    if not recover:
                        raise
                    audio = index.find_companion_audio(member, wave)
                    if audio is None:
                        match = other_audio(wave)
                        if match is None:
                            raise
                        audio_archive, audio = match
                    location = f"{audio_archive.name}/" if audio_archive else ""
                    warnings[f"{member.filename}：WAVE {wave} 使用 {location}{audio.filename}"] = None
            except ChartError as exc:
                errors.append(f"{member.filename}:{section.line} [{COURSE_NAMES[difficulty]}]：{exc}")
                continue
            title = section.headers.get("TITLE") or PurePosixPath(zip_names(audio)[0]).stem
            key = (audio_archive, audio, name_key(title))
            if key not in songs:
                songs[key] = Song(audio, section.headers | {"TITLE": title}, audio_archive=audio_archive)
            song = songs[key]
            for header, value in section.headers.items():
                if value and not song.metadata.get(header):
                    song.metadata[header] = value
            song.sections.setdefault(difficulty, []).append((member, section))
            if song.background is None and (image := section.headers.get("BGIMAGE")):
                try:
                    picture = index.find_member(member, image, "BGIMAGE")
                    if PurePosixPath(picture.filename).suffix.casefold() not in IMAGE_SUFFIXES:
                        raise ChartError(f"BGIMAGE 仅支持 JPG 和 PNG：{image}")
                    song.background = picture
                except ChartError as exc:
                    warnings[f"{member.filename}：{exc}"] = None
    return list(songs.values()), list(warnings), errors


def render_song(song: Song, args: argparse.Namespace) -> tuple[str, list[OsuMap], list[str]]:
    audio_name = "audio" + PurePosixPath(zip_names(song.audio)[0]).suffix.casefold()
    maps = []
    errors = []
    for difficulty, sections in sorted(song.sections.items()):
        priority = min(PLAYER_PRIORITY[section.player] for _, section in sections)
        options = [(member, section) for member, section in sections
                   if PLAYER_PRIORITY[section.player] == priority]
        variant = 1
        for member, section in options:
            try:
                try:
                    chart = compile_chart(section, ROUTES[args.branch], args.offset_ms, args.keep_scroll)
                except ChartError:
                    if not args.recover:
                        raise
                    chart = compile_chart(
                        section, ROUTES[args.branch], args.offset_ms, args.keep_scroll, repair_rolls=True,
                    )
                if section.player:
                    chart.warnings.append(f"仅有双人谱，采用 #START {section.player}")
                if variant > 1:
                    chart.warnings.append(f"保留 {member.filename}:{section.line} 的同难度版本")
                metadata = song.metadata | {key: value for key, value in section.headers.items() if value}
                metadata["TITLE"] = song.metadata["TITLE"]
                maps.append(render_osu(chart, audio_name, metadata, variant=variant))
                variant += 1
            except ChartError as exc:
                errors.append(f"{member.filename}:{section.line} [{COURSE_NAMES[difficulty]}]：{exc}")
    return audio_name, maps, errors


def safe_stem(name: str) -> str:
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:100].strip(" .")
    if not stem:
        return "beatmap"
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", stem.split(".", 1)[0]):
        return "_" + stem
    return stem


def assign_path(output: Path, stem: str, planned: set[str]) -> Path:
    stem = safe_stem(stem)
    name = stem + ".osz"
    number = 2
    while name_key(name) in planned:
        name = f"{stem} ({number}).osz"
        number += 1
    planned.add(name_key(name))
    return output / name


def write_osz(
    source: ZipFile, audio: ZipInfo, audio_name: str, maps: list[OsuMap],
    destination: Path, overwrite: bool, background: Background | None = None,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, prefix=".tja2osz-", suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
    try:
        with ZipFile(temporary, "w") as archive:
            with source.open(audio) as music, archive.open(audio_name, "w") as output:
                header = music.read(512)
                if audio_name.endswith(".ogg"):
                    first_packet = 27 + header[26] if len(header) >= 27 else 0
                    valid = header.startswith(b"OggS") and header[first_packet:].startswith(b"\x01vorbis")
                else:
                    valid = header.startswith(b"ID3") or (
                        len(header) >= 4 and header[0] == 0xFF and header[1] & 0xE6 == 0xE2
                    )
                if not valid:
                    raise ChartError(f"音频内容与扩展名不匹配：{audio.filename}")
                output.write(header)
                copyfileobj(music, output, length=1024 * 1024)
            if background:
                archive.writestr(background.name, background.data)
                if background.credit:
                    archive.writestr("background-credit.txt", background.credit.encode("utf-8"))
            for beatmap in maps:
                data = add_background(beatmap.data, background.name) if background else beatmap.data
                archive.writestr(beatmap.filename, data, compress_type=ZIP_DEFLATED)
        if overwrite:
            temporary.replace(destination)
        elif os.name == "nt":
            temporary.rename(destination)
        else:
            os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def read_background(
    source: ZipFile, embedded: ZipInfo | None, item: GalleryItem | None, prefer_gallery: bool,
) -> Background | None:
    candidates = (item, embedded) if prefer_gallery else (embedded, item)
    for candidate in candidates:
        if candidate is not None:
            try:
                if isinstance(candidate, GalleryItem):
                    return candidate.load()
                if candidate.file_size > MAX_PICTURE_BYTES:
                    raise ValueError(f"{candidate.filename} 超过 16 MiB")
                return make_background(source.read(candidate), candidate.filename)
            except (ValueError, OSError, BadZipFile, RuntimeError, CompressionError) as exc:
                print(f"  [曲绘提示] {exc}")
    return None


def show_result(destination: Path, maps: list[OsuMap], background: Background | None) -> None:
    print(f"  [完成] {destination}")
    if background:
        print(f"    曲绘：{background.label}")
    metadata_warnings: set[str] = set()
    for beatmap in maps:
        counts = beatmap.counts
        taps = sum(counts[code] for code in ("1", "2", "3", "4", "A", "B"))
        print(f"    {beatmap.name}: {taps} 咚/咔，{counts['5'] + counts['6']} 连打，"
              f"{counts['7'] + counts['9']} 气球")
        for warning in beatmap.warnings:
            if warning.startswith(("缺少日文罗马化词典", "部分汉字缺少词典读音")):
                if warning in metadata_warnings:
                    continue
                metadata_warnings.add(warning)
            print(f"      [提示] {warning}")


def main(argv: list[str] | None = None, *, default_directory: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="将 TJA ZIP 转为 osu!taiko OSZ，支持文件夹批量转换。")
    parser.add_argument("--version", action="version", version=f"tja2osz {__version__}")
    parser.add_argument("input", type=Path, nargs="?", help="ZIP 文件或包含 ZIP 的文件夹")
    parser.add_argument("-o", "--output", type=Path, help=f"输出文件夹，默认在输入旁生成 {OUTPUT_DIRECTORY}")
    parser.add_argument("-r", "--recursive", action="store_true", help="扫描输入文件夹的子目录")
    parser.add_argument("--branch", choices=tuple(ROUTES), default="master", help="固定分支路线，默认 master")
    parser.add_argument("--keep-scroll", action="store_true", help="保留可映射的 TJA 滚速变化，默认统一 1 倍")
    parser.add_argument("--offset-ms", default="0", help="额外整体校准毫秒，正值使音符更晚")
    parser.add_argument("--encoding", help="手动指定 TJA 文本编码，例如 cp932、gb18030")
    parser.add_argument("--overwrite", action="store_true", help="替换已有的同名 OSZ")
    parser.add_argument("--recover", action="store_true", help="兼容旧谱的长音、文件结尾和可确认的音频别名")
    gallery_options = parser.add_mutually_exclusive_group()
    gallery_options.add_argument("--background-dir", type=Path, help="按文件名顺序使用本地 JPG 或 PNG 曲绘")
    gallery_options.add_argument("--commons-category", help="按 Wikimedia Commons 分类顺序下载公开授权的曲绘")
    parser.add_argument("--background-start", type=int, default=1, help="从图库第几张开始，默认 1")
    parser.add_argument("--cycle-backgrounds", action="store_true", help="本地图库用完后从第一张继续")
    args = parser.parse_args(argv)
    if args.cycle_backgrounds and not args.background_dir:
        parser.error("--cycle-backgrounds 需要 --background-dir")
    if args.background_start < 1:
        parser.error("--background-start 必须为正整数")
    if args.background_dir and not args.background_dir.is_dir():
        parser.error(f"找不到曲绘目录：{args.background_dir}")
    try:
        args.offset_ms = number(args.offset_ms, "--offset-ms")
        if args.encoding:
            lookup(args.encoding)
    except (ChartError, LookupError) as exc:
        parser.error(str(exc))

    work_directory = default_directory or Path.cwd()
    input_path = args.input
    if input_path is None and sys.stdin.isatty():
        try:
            answer = input("输入 ZIP 或文件夹路径（回车使用默认目录）：").strip().strip('"')
        except (EOFError, KeyboardInterrupt):
            return 1
        if answer:
            input_path = Path(answer)
    input_path = (input_path or work_directory).expanduser().resolve()
    if input_path.is_dir():
        candidates = input_path.rglob("*") if args.recursive else input_path.iterdir()
        archives = sorted((path for path in candidates if path.suffix.casefold() == ".zip" and path.is_file()),
                          key=lambda path: name_key(str(path)))
        base = input_path
    elif input_path.is_file() and input_path.suffix.casefold() == ".zip":
        archives, base = [input_path], input_path.parent
    else:
        parser.error(f"找不到 ZIP 文件或文件夹：{input_path}")
    if not archives:
        print(f"未找到 ZIP：{input_path}", file=sys.stderr)
        return 1

    output = (args.output or base / OUTPUT_DIRECTORY).expanduser().resolve()
    explicit_gallery = bool(args.background_dir or args.commons_category)
    gallery_dir = next((p for p in (args.background_dir, base / "backgrounds", work_directory / "backgrounds")
                        if p is not None and p.is_dir()), None)
    gallery: Iterator[GalleryItem] | None = None
    if args.commons_category:
        gallery = commons_gallery(args.commons_category)
    elif gallery_dir:
        gallery = local_gallery(gallery_dir)
        if args.cycle_backgrounds:
            gallery = cycle(gallery)
    if gallery is not None:
        gallery = islice(gallery, args.background_start - 1, None)
    skipped_gallery_slots = 0
    planned: set[str] = set()
    converted = difficulties = skipped = failed = 0
    for path in archives:
        print(f"[ZIP] {path}")
        try:
            with ZipFile(path) as source:
                songs, warnings, errors = load_songs(
                    source, args.encoding, recover=args.recover, other_archives=[p for p in archives if p != path],
                )
                for warning in warnings:
                    print(f"  [提示] {warning}")
                for error in errors:
                    print(f"  [错误] {error}")
                failed += len(errors)
                if not songs:
                    print("  [跳过] 没有可转换的 TJA 谱面")
                    skipped += 1
                    continue
                for song in songs:
                    stem = path.stem if len(songs) == 1 else f"{path.stem} - {song.metadata['TITLE']}"
                    destination = assign_path(output, stem, planned)
                    use_gallery = gallery is not None and (explicit_gallery or song.background is None)
                    if not args.overwrite and destination.exists():
                        print(f"  [跳过] {destination} 已存在")
                        skipped += 1
                        skipped_gallery_slots += use_gallery
                        continue
                    try:
                        audio_name, maps, errors = render_song(song, args)
                        for error in errors:
                            print(f"  [错误] {error}")
                        failed += len(errors)
                        if not maps:
                            continue
                        item = None
                        if use_gallery:
                            try:
                                item = next(islice(gallery, skipped_gallery_slots, None), None)
                            except (ValueError, OSError, KeyError) as exc:
                                print(f"  [曲绘提示] 无法读取图库：{exc}")
                                gallery = None
                            if item is None and gallery is not None:
                                print("  [曲绘提示] 图库已用完，后续使用包内曲绘或继续转换")
                                gallery = None
                            skipped_gallery_slots = 0
                        background = read_background(source, song.background, item, explicit_gallery)
                        if song.audio_archive:
                            with ZipFile(song.audio_archive) as audio_source:
                                write_osz(
                                    audio_source, song.audio, audio_name, maps, destination, args.overwrite, background,
                                )
                        else:
                            write_osz(source, song.audio, audio_name, maps, destination, args.overwrite, background)
                        show_result(destination, maps, background)
                        converted += 1
                        difficulties += len(maps)
                    except CONVERSION_ERRORS as exc:
                        print(f"  [错误] {song.metadata['TITLE']}：{exc}")
                        failed += 1
        except CONVERSION_ERRORS as exc:
            print(f"  [错误] {path.name}：{exc}")
            failed += 1
    print(f"完成 {converted} 个 OSZ，共 {difficulties} 个难度，跳过 {skipped} 项，失败 {failed} 项。输出目录 {output}")
    return int(failed != 0)


def console_main(*, default_directory: Path | None = None) -> int:
    if os.name == "nt" and not os.environ.get("PYTHONIOENCODING"):
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    return main(default_directory=default_directory)
