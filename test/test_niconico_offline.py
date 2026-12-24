"""Niconico 平台离线测试: 只经由 ParseHub 对外接口, 替换 httpx 传输层与 yt-dlp 元数据请求."""

import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from parsehub import ContentUnavailableError, LoginRequiredError, ParseError, ParseHub, UnsupportedError
from parsehub.types import ImageParseResult, Platform, VideoParseResult

YTDLP_JSON_RUNNER = "parsehub.parsers.base.ytdlp._run_ytdlp_json"
FIXTURES = Path(__file__).parent / "fixtures" / "niconico"
GUEST_PAGE = (FIXTURES / "seiga_im10000000_guest.html").read_text(encoding="utf-8")
GUEST_THUMB = "https://lohas.nicoseiga.jp/thumb/10000000i?1578571990"

_RealAsyncClient = httpx.AsyncClient


class FakeSeigaSite:
    """替换 httpx 传输层: 按 URL (不含 query) 返回预设响应, 并记录请求"""

    def __init__(self, routes: dict[str, Callable[[httpx.Request], httpx.Response]]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = str(request.url.copy_with(query=None))
        if key not in self.routes:
            return httpx.Response(599, text=f"unexpected request: {request.url}")
        return self.routes[key](request)

    def patch(self) -> Any:
        transport = httpx.MockTransport(self._handle)
        return patch("httpx.AsyncClient", side_effect=lambda *a, **kw: _RealAsyncClient(*a, transport=transport, **kw))

    def requested(self, url: str) -> bool:
        return any(str(r.url.copy_with(query=None)) == url for r in self.requests)


def page(html: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(200, text=html, headers={"Content-Type": "text/html; charset=utf-8"})


def redirect(location: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(302, headers={"Location": location})


SEIGA_PAGE_URL = "https://seiga.nicovideo.jp/seiga/im10000000"
SEIGA_SOURCE_URL = "https://seiga.nicovideo.jp/image/source/10000000"
LOGIN_REDIRECT = "https://seiga.nicovideo.jp/login/redirect?next_url=%2Fseiga%2Fim10000000"
ORIGINAL_URL = "https://lohas.nicoseiga.jp/priv/0123abcd/1798000000/10000000"


class FakeYtDlp:
    """替换 yt-dlp 元数据请求: 记录收到的参数, 返回固定的视频信息 JSON

    reject_cookie: 带 cookie 时像真实 yt-dlp 遇到失效 session 那样报错
    """

    def __init__(self, info: dict[str, Any] | None = None, *, reject_cookie: bool = False) -> None:
        self.reject_cookie = reject_cookie
        self.info = info or {
            "title": "新・豪血寺一族 -煩悩解放 - レッツゴー！陰陽師",
            "description": "レッツゴー！陰陽師（フルコーラスバージョン）",
            "duration": 320,
            "width": 512,
            "height": 384,
            "thumbnail": "https://nicovideo.cdn.nimg.jp/thumbnails/9/9",
            "webpage_url": "https://www.nicovideo.jp/watch/sm9",
            "live_status": "not_live",
        }
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, url: str, cli_args: list[str], *, proxy: str | None = None, cookie_text: str | None = None
    ) -> dict[str, Any]:
        self.calls.append({"url": url, "proxy": proxy, "cookie_text": cookie_text})
        if self.reject_cookie and cookie_text:
            raise RuntimeError("ERROR: [niconico] sm9: Invalid session, re-login required")
        return self.info


class TestNiconicoUrlMatching(unittest.TestCase):
    def test_video_and_seiga_urls_are_recognized_as_niconico(self):
        parsehub = ParseHub()
        urls = [
            "https://www.nicovideo.jp/watch/sm9",
            "https://www.nicovideo.jp/watch/so38016254",
            "https://www.nicovideo.jp/watch/nm2829323",
            "https://sp.nicovideo.jp/watch/sm9",
            "https://nico.ms/sm9",
            "nico.ms/sm9",
            "https://www.nicovideo.jp/watch/sm9?ref=share&playlist=abc",
            "https://seiga.nicovideo.jp/seiga/im10000000",
            "https://sp.seiga.nicovideo.jp/seiga/#!/im10000000",
            "https://nico.ms/im10000000",
            "看看这个 https://www.nicovideo.jp/watch/sm9 很好看",
        ]

        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(parsehub.get_platform(url), Platform.NICONICO)

    def test_unsupported_niconico_urls_are_not_matched(self):
        parsehub = ParseHub()
        urls = [
            "https://live.nicovideo.jp/watch/lv345678901",
            "https://sp.live.nicovideo.jp/watch/lv345678901",
            "https://manga.nicovideo.jp/watch/mg123456",
            "https://seiga.nicovideo.jp/user/illust/13584781",
            "https://www.nicovideo.jp/mylist/12345",
            "https://www.nicovideo.jp/user/12345/mylist/678",
            "https://nico.ms/mylist/12345",
            "https://www.nicovideo.jp/series/12345",
            "https://www.nicovideo.jp/tag/VOCALOID",
        ]

        for url in urls:
            with self.subTest(url=url):
                self.assertIsNone(parsehub.get_platform(url))

    def test_niconico_is_listed_once_with_video_and_image_types(self):
        platforms = [p for p in ParseHub().get_platforms() if p["id"] == "niconico"]

        self.assertEqual(len(platforms), 1)
        self.assertEqual(platforms[0]["name"], "Niconico")
        self.assertEqual(platforms[0]["supported_types"], ["视频", "图文"])


class TestNiconicoVideo(unittest.IsolatedAsyncioTestCase):
    async def test_short_and_mobile_links_are_parsed_as_the_canonical_watch_page(self):
        for url in ["https://nico.ms/sm9?ref=share", "https://sp.nicovideo.jp/watch/sm9?cp_in=wt_top"]:
            with self.subTest(url=url):
                ytdlp = FakeYtDlp()
                with patch(YTDLP_JSON_RUNNER, ytdlp):
                    result = await ParseHub().parse(url)

                self.assertEqual(ytdlp.calls[0]["url"], "https://www.nicovideo.jp/watch/sm9")
                self.assertIsInstance(result, VideoParseResult)
                self.assertEqual(result.platform, Platform.NICONICO)
                self.assertEqual(result.raw_url, "https://www.nicovideo.jp/watch/sm9")
                self.assertEqual(result.title, "新・豪血寺一族 -煩悩解放 - レッツゴー！陰陽師")
                self.assertEqual(result.content, "レッツゴー！陰陽師（フルコーラスバージョン）")
                self.assertEqual(result.media.duration, 320)
                self.assertEqual((result.media.width, result.media.height), (512, 384))
                self.assertEqual(result.media.thumb_url, "https://nicovideo.cdn.nimg.jp/thumbnails/9/9")

    async def test_login_cookie_is_passed_to_ytdlp_as_netscape_cookie_for_nicovideo(self):
        ytdlp = FakeYtDlp()
        with patch(YTDLP_JSON_RUNNER, ytdlp):
            await ParseHub().parse("https://www.nicovideo.jp/watch/sm9", cookie="user_session=user_session_123_abc")

        self.assertEqual(
            ytdlp.calls[0]["cookie_text"],
            "# Netscape HTTP Cookie File\n.nicovideo.jp\tTRUE\t/\tFALSE\t0\tuser_session\tuser_session_123_abc\n",
        )

    async def test_no_cookie_is_passed_to_ytdlp_when_none_is_configured(self):
        ytdlp = FakeYtDlp()
        with patch(YTDLP_JSON_RUNNER, ytdlp):
            await ParseHub().parse("https://www.nicovideo.jp/watch/sm9")

        self.assertIsNone(ytdlp.calls[0]["cookie_text"])

    async def test_live_broadcast_metadata_is_rejected_as_unsupported(self):
        ytdlp = FakeYtDlp({**FakeYtDlp().info, "live_status": "is_live"})
        with patch(YTDLP_JSON_RUNNER, ytdlp), self.assertRaisesRegex(UnsupportedError, "直播"):
            await ParseHub().parse("https://www.nicovideo.jp/watch/sm9")

    async def test_expired_cookie_falls_back_to_guest_parse(self):
        ytdlp = FakeYtDlp(reject_cookie=True)
        with patch(YTDLP_JSON_RUNNER, ytdlp):
            result = await ParseHub().parse("https://www.nicovideo.jp/watch/sm9", cookie="user_session=expired")

        self.assertIsInstance(result, VideoParseResult)
        self.assertEqual(result.title, "新・豪血寺一族 -煩悩解放 - レッツゴー！陰陽師")
        self.assertEqual([bool(c["cookie_text"]) for c in ytdlp.calls], [True, False])
        # bot 依据带 cookie 的回退记录判定 cookie 失效并告警
        self.assertEqual(len(result.fallback_errors), 1)
        self.assertTrue(result.fallback_errors[0].cookie)
        self.assertTrue(result.fallback_errors[0].error.cookie)

    async def test_unavailable_video_with_cookie_is_not_retried_as_guest(self):
        ytdlp = FakeYtDlp({**FakeYtDlp().info, "live_status": "is_live"})
        with patch(YTDLP_JSON_RUNNER, ytdlp), self.assertRaises(UnsupportedError):
            await ParseHub().parse("https://www.nicovideo.jp/watch/sm9", cookie="user_session=user_session_123_abc")

        self.assertEqual(len(ytdlp.calls), 1)


class TestNiconicoSeiga(unittest.IsolatedAsyncioTestCase):
    async def test_guest_gets_thumbnail_with_title_author_and_description(self):
        site = FakeSeigaSite({SEIGA_PAGE_URL: page(GUEST_PAGE)})
        with site.patch():
            result = await ParseHub().parse("https://sp.seiga.nicovideo.jp/seiga/#!/im10000000")

        self.assertIsInstance(result, ImageParseResult)
        self.assertEqual(result.platform, Platform.NICONICO)
        self.assertEqual(result.raw_url, SEIGA_PAGE_URL)
        self.assertEqual(result.title, "おさむい")
        self.assertIn("すやぁ・・・", result.content)
        self.assertIn("コロ", result.content)
        self.assertIn("缩略图", result.content)
        self.assertIn("2020年01月09日 21:00:10", result.content)
        self.assertEqual([m.url for m in result.media], [GUEST_THUMB])
        self.assertFalse(site.requested(SEIGA_SOURCE_URL))
        self.assertEqual(result.fallback_errors, [])

    async def test_multiline_description_is_taken_in_full_from_the_page_body(self):
        html = GUEST_PAGE.replace(
            '<div class="lg_txt_illust">すやぁ・・・</div>',
            '<div class="lg_txt_illust">すやぁ・・・<br>\n二行目もある</div>',
        )
        site = FakeSeigaSite({SEIGA_PAGE_URL: page(html)})
        with site.patch():
            result = await ParseHub().parse(SEIGA_PAGE_URL)

        self.assertIn("すやぁ・・・\n二行目もある", result.content)

    async def test_logged_in_user_gets_original_image_with_its_real_extension(self):
        site = FakeSeigaSite(
            {
                SEIGA_PAGE_URL: page(GUEST_PAGE),
                SEIGA_SOURCE_URL: redirect("https://lohas.nicoseiga.jp/o/0123abcd/1798000000/10000000"),
                ORIGINAL_URL: lambda _: httpx.Response(200, headers={"Content-Type": "image/png"}),
            }
        )
        with site.patch():
            result = await ParseHub().parse("https://nico.ms/im10000000", cookie="user_session=user_session_123_abc")

        self.assertEqual([m.url for m in result.media], [ORIGINAL_URL])
        # 原图地址没有扩展名, 按 Content-Type 决定, 避免 png 存成 .jpg
        self.assertEqual(result.media[0].ext, "png")
        self.assertNotIn("缩略图", result.content)
        source_request = next(r for r in site.requests if r.url.path == "/image/source/10000000")
        self.assertIn("user_session=user_session_123_abc", source_request.headers.get("cookie", ""))

    async def test_original_is_kept_as_jpg_when_its_type_cannot_be_checked(self):
        site = FakeSeigaSite(
            {
                SEIGA_PAGE_URL: page(GUEST_PAGE),
                SEIGA_SOURCE_URL: redirect("https://lohas.nicoseiga.jp/o/0123abcd/1798000000/10000000"),
                ORIGINAL_URL: lambda _: httpx.Response(503),
            }
        )
        with site.patch():
            result = await ParseHub().parse(SEIGA_PAGE_URL, cookie="user_session=user_session_123_abc")

        self.assertEqual([(m.url, m.ext) for m in result.media], [(ORIGINAL_URL, "jpg")])
        self.assertEqual(result.fallback_errors, [])

    async def test_expired_cookie_falls_back_to_thumbnail(self):
        site = FakeSeigaSite(
            {
                SEIGA_PAGE_URL: page(GUEST_PAGE),
                SEIGA_SOURCE_URL: redirect("/login/redirect?next_url=%2Fimage%2Fsource%2F10000000"),
            }
        )
        with site.patch():
            result = await ParseHub().parse(SEIGA_PAGE_URL, cookie="user_session=expired")

        self.assertEqual([m.url for m in result.media], [GUEST_THUMB])
        self.assertIn("缩略图", result.content)
        # bot 依据带 cookie 的回退记录判定 cookie 失效并告警
        self.assertEqual(len(result.fallback_errors), 1)
        self.assertTrue(result.fallback_errors[0].cookie)
        self.assertTrue(result.fallback_errors[0].error.cookie)

    async def test_login_only_illust_requires_login_for_guest(self):
        site = FakeSeigaSite({SEIGA_PAGE_URL: redirect(LOGIN_REDIRECT)})
        with site.patch(), self.assertRaises(LoginRequiredError):
            await ParseHub().parse(SEIGA_PAGE_URL)

    async def test_login_redirect_with_cookie_is_reported_as_cookie_failure(self):
        site = FakeSeigaSite({SEIGA_PAGE_URL: redirect(LOGIN_REDIRECT)})
        with site.patch(), self.assertRaises(ParseError) as ctx:
            await ParseHub().parse(SEIGA_PAGE_URL, cookie="user_session=expired")

        self.assertNotIsInstance(ctx.exception, ContentUnavailableError)
        self.assertTrue(ctx.exception.cookie)

    async def test_missing_illust_is_reported_as_unavailable(self):
        site = FakeSeigaSite({SEIGA_PAGE_URL: lambda _: httpx.Response(404, text="Not Found")})
        with site.patch(), self.assertRaises(ContentUnavailableError):
            await ParseHub().parse(SEIGA_PAGE_URL, cookie="user_session=user_session_123_abc")


if __name__ == "__main__":
    unittest.main()
