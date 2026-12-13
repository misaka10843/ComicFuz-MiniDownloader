from pathlib import Path

from cbz.comic import ComicInfo
from cbz.constants import AgeRating, Format, Manga, PageType, YesNo
from cbz.page import PageInfo

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp'}


def package_cbz(output_root: str, folder: str, title: str, series: str) -> Path:
    """把 folder 下的图片打包成 cbz，返回压缩包路径"""
    source = Path(output_root) / folder
    paths = sorted(
        (p for p in source.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS),
        key=lambda p: p.name,
    )
    pages = [
        PageInfo.load(path=path, type=PageType.FRONT_COVER if i == 0 else PageType.STORY)
        for i, path in enumerate(paths)
    ]
    comic = ComicInfo.from_pages(
        pages=pages,
        title=title,
        series=series,
        language_iso='ja',
        format=Format.WEB_COMIC,
        black_white=YesNo.NO,
        manga=Manga.YES,
        age_rating=AgeRating.PENDING,
    )
    target = source.parent / f'{title}.cbz'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(comic.pack())
    return target
