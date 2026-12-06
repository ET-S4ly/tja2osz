"""Optional osu! backgrounds from a local folder or Wikimedia Commons."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from html import unescape
from io import BytesIO
from pathlib import Path
import json
import re
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

from . import __version__


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}
MAX_PICTURE_BYTES = 16 * 1024 * 1024
LARGE_PICTURE_BOUND = (1920, 1920)
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = f"tja2osz/{__version__} (local osu!taiko beatmap background converter)"


@dataclass(frozen=True)
class Background:
    name: str
    data: bytes
    label: str
    credit: str = ""


def make_background(data: bytes, label: str, credit: str = "") -> Background:
    if data.startswith(b"\xff\xd8\xff"):
        suffix = ".jpg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        suffix = ".png"
    else:
        raise ValueError(f"{label} 的内容不是 JPG 或 PNG")
    return Background("background" + suffix, data, label, credit)


def downsize_local_picture(path: Path) -> bytes:
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError(f"{path.name} 超过 16 MiB，请安装 Pillow 以缩小包内副本") from exc
    with Image.open(path) as picture:
        image_format = picture.format
        picture.thumbnail(LARGE_PICTURE_BOUND, Image.Resampling.LANCZOS)
        resized = ImageOps.exif_transpose(picture)
        with BytesIO() as buffer:
            if image_format == "JPEG":
                resized.convert("RGB").save(buffer, "JPEG", quality=92)
            else:
                resized.save(buffer, "PNG")
            return buffer.getvalue()


@dataclass(frozen=True)
class GalleryItem:
    path: Path | str
    label: str
    credit: str = ""

    def load(self) -> Background:
        if isinstance(self.path, Path):
            if self.path.stat().st_size > MAX_PICTURE_BYTES:
                data = downsize_local_picture(self.path)
            else:
                with self.path.open("rb") as stream:
                    data = stream.read(MAX_PICTURE_BYTES + 1)
            attribution = self.path.with_suffix(".txt")
            credit = attribution.read_text(encoding="utf-8-sig") if attribution.is_file() else ""
        else:
            data = request_bytes(self.path, MAX_PICTURE_BYTES)
            credit = self.credit
        if len(data) > MAX_PICTURE_BYTES:
            raise ValueError(f"{self.label} 超过 16 MiB")
        return make_background(data, self.label, credit)


def local_gallery(path: Path) -> Iterator[GalleryItem]:
    def order(image: Path) -> tuple:
        parts = tuple(int(part) if i % 2 else part
                      for i, part in enumerate(re.split(r"(\d+)", image.name.casefold())))
        return parts, image.name

    candidates = sorted(
        (p for p in path.iterdir() if p.is_file() and p.suffix.casefold() in IMAGE_SUFFIXES),
        key=order,
    )
    for candidate in candidates:
        yield GalleryItem(candidate, candidate.name)


def request_bytes(url: str, limit: int) -> bytes:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=12) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Wikimedia Commons 返回的文件超过大小限制")
    return data


def commons_query(**params) -> dict:
    query = urlencode({"action": "query", "format": "json", "formatversion": "2", "maxlag": "5", **params})
    data = json.loads(request_bytes(f"{COMMONS_API}?{query}", 4 * 1024 * 1024))
    if "error" in data:
        error = data["error"]
        raise ValueError(f"Wikimedia Commons 响应：{error.get('info', error.get('code', '未知错误'))}")
    return data


def commons_gallery(category: str) -> Iterator[GalleryItem]:
    title = category.strip()
    if "://" in title:
        link = urlsplit(title)
        if link.scheme != "https" or link.hostname != "commons.wikimedia.org" or not link.path.startswith("/wiki/"):
            raise ValueError("请填写 Wikimedia Commons 的分类名或 /wiki/Category:… 链接")
        title = unquote(link.path[len("/wiki/"):]).replace("_", " ")
    if not title.casefold().startswith("category:"):
        title = "Category:" + title
    continuation = {}
    while True:
        listing = commons_query(
            list="categorymembers", cmtitle=title, cmtype="file", cmsort="sortkey",
            cmdir="asc", cmlimit=20, **continuation,
        )
        members = listing["query"]["categorymembers"]
        supported = [m for m in members if Path(m["title"]).suffix.casefold() in IMAGE_SUFFIXES]
        if supported:
            details = commons_query(
                pageids="|".join(str(m["pageid"]) for m in supported), prop="imageinfo",
                iiprop="url|extmetadata", iiurlwidth=1280,
                iiextmetadatafilter="Artist|Attribution|License|LicenseShortName|LicenseUrl",
            )
            by_id = {page["pageid"]: page for page in details["query"]["pages"]}
            for member in supported:
                for info in by_id.get(member["pageid"], {}).get("imageinfo", ()):
                    item = commons_item(member["title"], info)
                    if item is not None:
                        yield item
        continuation = listing.get("continue", {})
        if not continuation:
            return


def commons_item(title: str, info: dict) -> GalleryItem | None:
    metadata = info.get("extmetadata", {})

    def value(field: str) -> str:
        return " ".join(unescape(re.sub(r"<[^>]*>", " ", metadata.get(field, {}).get("value", ""))).split())

    licence = value("License").lower()
    licence_name = value("LicenseShortName")
    if not re.fullmatch(r"(?:pd|cc-zero|cc-by(?:-sa)?-[0-9.]+)", licence):
        return None
    author = value("Attribution") or value("Artist")
    if licence.startswith("cc-by") and not author:
        return None
    image_url = info.get("thumburl") or info.get("url", "")
    image_host = urlsplit(image_url)
    if image_host.scheme != "https" or image_host.hostname not in {"upload.wikimedia.org", "thumb.wikimedia.org"}:
        return None
    page = info.get("descriptionurl", "")
    if not page:
        return None
    credit = "\n".join(part for part in (
        title.removeprefix("File:"), author, licence_name or licence, value("LicenseUrl"), page,
    ) if part) + "\n"
    return GalleryItem(image_url, title.removeprefix("File:"), credit)
