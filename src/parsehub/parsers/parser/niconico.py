import re

from ...provider_api.niconico import NicoSeiga, SeigaIllust, seiga_page_url
from ...types import AnyParseResult, ImageParseResult, ImageRef
from ...types.platform import Platform
from ...utils.fallback import FallbackStage
from ..base.base import BaseParser
from ..base.ytdlp import YtParser
from .youtube import YtbParse

_ID_BOUNDARY = r"(?=$|[/?#])"
"""编号之后必须是链接结尾或 / ? #, 避免 sm9 匹配到 sm9abc"""
VIDEO_PATTERN = (
    r"(?:https?://)?(?:(?:(?:www|sp)\.)?nicovideo\.jp/watch|nico\.ms)"
    rf"/(?P<video_id>(?:sm|so|nm)\d+){_ID_BOUNDARY}"
)
SEIGA_PATTERN = (
    r"(?:https?://)?(?:seiga\.nicovideo\.jp/seiga/|sp\.seiga\.nicovideo\.jp/seiga/#!/|nico\.ms/)"
    rf"im(?P<image_id>\d+){_ID_BOUNDARY}"
)


class NiconicoYtParse(YtParser, register=False):
    """Niconico 视频: 交给 yt-dlp, 登录 cookie 以 Netscape 格式传入"""

    def get_cookie_text(self) -> str | None:
        return YtbParse.to_netscape_cookie(self.cookie.get_value(), "nicovideo.jp")


class NiconicoParse(BaseParser):
    """Niconico: 视频交给 yt-dlp, 静画 (单张插画) 解析页面"""

    __platform__ = Platform.NICONICO
    __supported_type__ = ["视频", "图文"]
    __match__ = rf"^(?:{VIDEO_PATTERN}|{SEIGA_PATTERN})"

    async def get_raw_url(self, url: str, *, clean_all: bool = False, headers: dict | None = None) -> str:
        """短链 / 手机版链接统一为规范链接, 不发网络请求"""
        url = await super().get_raw_url(url, clean_all=clean_all, headers=headers)
        if m := re.match(VIDEO_PATTERN, url):
            return f"https://www.nicovideo.jp/watch/{m['video_id']}"
        if m := re.match(SEIGA_PATTERN, url):
            return seiga_page_url(m["image_id"])
        return url

    async def _do_parse(self, raw_url: str) -> AnyParseResult:
        if m := re.match(SEIGA_PATTERN, raw_url):
            return await self._parse_seiga(m["image_id"])
        return await NiconicoYtParse(proxy=self.proxy, cookie=self.cookie)._do_parse(raw_url)

    async def _parse_seiga(self, image_id: str) -> ImageParseResult:
        api = NicoSeiga(proxy=self.proxy, cookie=self.cookie.get_value())
        illust = await api.get_illust(image_id)

        async def original() -> tuple[str, bool]:
            return await api.get_original_url(image_id), True

        async def thumbnail() -> tuple[str, bool]:
            return illust.thumb_url, False

        if self.cookie:
            # 原图失败时记录为带 cookie 的回退错误, bot 据此判定 cookie 失效
            image_url, is_original = await self._fallback(
                FallbackStage("原图", original, cookie=True),
                FallbackStage("缩略图", thumbnail),
            )
        else:
            image_url, is_original = await thumbnail()

        return ImageParseResult(
            title=illust.title,
            photo=[ImageRef(url=image_url)],
            content=self._seiga_content(illust, is_original),
        )

    @staticmethod
    def _seiga_content(illust: SeigaIllust, is_original: bool) -> str:
        lines = [
            illust.description,
            f"作者: {illust.author}" if illust.author else "",
            f"发布时间: {illust.published_at}" if illust.published_at else "",
            "" if is_original else "未登录或 Cookie 无效, 仅获取到缩略图 (低画质)",
        ]
        return "\n\n".join(line for line in lines if line)


__all__ = ["NiconicoParse"]
