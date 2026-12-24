import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, Tag
from loguru import logger

from ..errors import ContentUnavailableError, LoginRequiredError, ParseError
from ..utils.helpers import UA

SEIGA_ROOT = "https://seiga.nicovideo.jp"


def seiga_page_url(image_id: str) -> str:
    """静画的规范链接"""
    return f"{SEIGA_ROOT}/seiga/im{image_id}"


@dataclass
class SeigaIllust:
    """静画 (单张插画) 页面上的信息"""

    title: str
    author: str
    description: str
    published_at: str
    """页面上显示的发布时间, 例: 2020年01月09日 21:00:10"""
    thumb_url: str
    """缩略图; 不登录也能获取"""


@dataclass
class SeigaOriginal:
    url: str
    ext: str
    """地址里没有扩展名, 按 Content-Type 判断; 原图可能是 png / gif"""


class NicoSeiga:
    def __init__(self, proxy: str | None = None, cookie: dict[str, str] | None = None):
        self.proxy = proxy
        self.cookie = cookie

    def _client(self) -> httpx.AsyncClient:
        cookies = {**(self.cookie or {}), "skip_fetish_warning": "1"}
        return httpx.AsyncClient(proxy=self.proxy, timeout=30, headers={"User-Agent": UA}, cookies=cookies)

    async def get_illust(self, image_id: str) -> SeigaIllust:
        async with self._client() as client:
            response = await client.get(seiga_page_url(image_id))

        if _redirects_to_login(response):
            if self.cookie:
                raise ParseError("Cookie 无效, 无法查看该静画")
            # 未登录时, 不存在的静画也会跳转到登录页, 无法区分
            raise LoginRequiredError("查看该静画 (也可能是静画不存在)")
        if response.status_code == 404:
            raise ContentUnavailableError("静画不存在或已删除")
        response.raise_for_status()
        return self._parse_page(response.text)

    async def get_original(self, image_id: str) -> SeigaOriginal:
        """原图: 原图入口会跳转到带签名的临时地址, 需要登录"""
        async with self._client() as client:
            response = await client.get(f"{SEIGA_ROOT}/image/source/{image_id}")
            if _redirects_to_login(response):
                raise ParseError("Cookie 无效, 无法获取原图")
            location = _redirect_location(response)
            if location is None:
                raise ParseError(f"获取原图地址失败: HTTP {response.status_code}")
            url = location.replace("/o/", "/priv/", 1)
            return SeigaOriginal(url=url, ext=await _image_ext(client, url))

    @staticmethod
    def _parse_page(html: str) -> SeigaIllust:
        """登录与未登录的页面布局不同; 标题和作者取自两者共有的面包屑导航, 缩略图取自 OpenGraph 标签"""
        soup = BeautifulSoup(html, "lxml")

        breadcrumb = soup.select_one("ul.sg_pankuzu")
        title_tag = breadcrumb.select_one("li.active [itemprop=title]") if breadcrumb else None
        author_tag = breadcrumb.select_one('a[href^="/user/illust/"] [itemprop=title]') if breadcrumb else None
        thumb_url = _meta(soup, "og:image")
        if not title_tag or not thumb_url:
            raise ParseError("解析静画页面失败")

        author_text = author_tag.find(string=True, recursive=False) if author_tag else None
        # 正文中的简介是全文, og:description 可能被截断, 只作兜底
        description_tag = soup.select_one("p.discription") or _guest_description(soup)
        date_tag = soup.select_one("li.date span.created") or soup.select_one("div.lg_txt_date")
        return SeigaIllust(
            title=title_tag.get_text(strip=True),
            author=str(author_text).strip() if author_text else "",
            description=(_block_text(description_tag) if description_tag else "") or _meta(soup, "og:description"),
            published_at=re.sub(r"\s*投稿$", "", date_tag.get_text(strip=True)) if date_tag else "",
            thumb_url=thumb_url,
        )


def _redirect_location(response: httpx.Response) -> str | None:
    if not response.is_redirect:
        return None
    return urljoin(str(response.url), response.headers["Location"])


_IMAGE_EXTS = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}


async def _image_ext(client: httpx.AsyncClient, url: str) -> str:
    """查不到类型时按 jpg 处理: 不能因此让原图失败, 否则会被误判为 cookie 失效"""
    try:
        response = await client.head(url)
    except httpx.HTTPError as e:
        logger.debug(f"获取原图类型失败, 按 jpg 处理: {e}")
        return "jpg"
    if not response.is_success:
        return "jpg"
    content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
    return _IMAGE_EXTS.get(content_type, "jpg")


def _redirects_to_login(response: httpx.Response) -> bool:
    """未登录或 cookie 失效时, Niconico 会跳转到登录页"""
    location = _redirect_location(response)
    if location is None:
        return False
    parsed = urlparse(location)
    return parsed.hostname == "account.nicovideo.jp" or parsed.path.startswith("/login")


def _meta(soup: BeautifulSoup, prop: str) -> str:
    tag = soup.find("meta", attrs={"property": prop})
    content = tag.get("content") if isinstance(tag, Tag) else None
    return content.strip() if isinstance(content, str) else ""


def _guest_description(soup: BeautifulSoup) -> Tag | None:
    """未登录布局: 简介是投稿者行与标签标题之间的那一行"""
    for tag in soup.select("#login_im .lg_txt_illust"):
        if not tag.find("strong") and not tag.select_one("span.bold"):
            return tag
    return None


def _block_text(tag: Tag) -> str:
    """<br> 转为换行, 其余空白按 HTML 规则折叠"""
    for br in tag.find_all("br"):
        br.replace_with("\x00")
    text = re.sub(r"\s+", " ", tag.get_text())
    return "\n".join(line.strip() for line in text.split("\x00")).strip()
