"""Playwright-powered Threads post & comment scraper with GraphQL/SSR extraction and spam filtering."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import random
import re
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit
import urllib.request

from ..core.models import CommentMode, SegmentItem

_USER_AGENTS = tuple(
    f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{version}.0.0.0 Safari/537.36"
    for platform in (
        "Windows NT 10.0; Win64; x64",
        "X11; Linux x86_64",
        "Macintosh; Intel Mac OS X 10_15_7",
    )
    for version in range(131, 141)
)


def _retry_after_seconds(value: str | None) -> int:
    """Honor a server's Retry-After header, with a bounded wait."""
    if not value:
        return 60
    try:
        seconds = int(value)
    except ValueError:
        try:
            seconds = int((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 60
    return max(1, min(seconds, 120))

_SPAM_PATTERNS = re.compile(
    r"(shopee\.vn|shope\.ee|s\.shopee|lazada\.vn|tiktok\.com/@|bio\s+link|link\s+mua|giỏ\s+hàng|aff|pass\s+đồ)",
    re.IGNORECASE,
)


def is_spam_comment(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    if _SPAM_PATTERNS.search(t):
        return True
    # Pure punctuation, single dot, or "chấm / hóng" noise
    alnum = re.sub(r"[^\wà-ỹÀ-Ỹ]", "", t)
    if len(alnum) < 3 or alnum.lower() in {"cham", "chấm", "hong", "hóng", "up"}:
        return True
    return False


def open_threads_login_session(profile_dir: Path) -> None:
    """Launch visible Chrome with a dedicated persistent profile for Threads login."""
    from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError, sync_playwright

    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel="chrome",
            headless=False,
            viewport={"width": 1100, "height": 820},
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            for target in ("https://www.threads.com/login", "https://www.threads.com/"):
                try:
                    response = page.goto(target, wait_until="domcontentloaded")
                    if response is not None and response.status == 429:
                        # A second navigation immediately after rate limiting
                        # only adds another request to the same browser profile.
                        break
                    if response is None or response.status < 400:
                        break
                except PlaywrightError as exc:
                    if "ERR_HTTP_RESPONSE_CODE_FAILURE" not in str(exc):
                        raise
                    # Chrome may show its own HTTP error page without returning
                    # a response. Leave it visible for the user to inspect.
                    break
            # Wait until the user closes the browser window after signing in.
            page.wait_for_event("close", timeout=600_000)
        except PlaywrightTimeoutError:
            pass
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def scrape_threads_url(
    url: str,
    *,
    profile_dir: Path,
    media_cache_dir: Path,
    comment_mode: str = CommentMode.TOP_LIKES_WITH_AUTHOR.value,
    max_comments: int = 6,
) -> tuple[str, list[SegmentItem]]:
    """Scrape a Threads post URL and return (title_slug, ordered SegmentItems)."""
    from playwright.sync_api import sync_playwright

    media_cache_dir.mkdir(parents=True, exist_ok=True)
    captured_payloads: list[Any] = []
    user_agent = random.choice(_USER_AGENTS)

    with sync_playwright() as p:
        use_persistent = (profile_dir / "Default").exists() or any(profile_dir.glob("*Cookie*"))
        if use_persistent:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel="chrome",
                headless=True,
                viewport={"width": 1280, "height": 1600},
                args=["--disable-blink-features=AutomationControlled"],
            )
        else:
            browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
            ctx = browser.new_context(
                viewport={"width": 1280, "height": 1600},
                locale="vi-VN",
                user_agent=user_agent,
            )

        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def _on_response(resp) -> None:
            if "graphql" in resp.url or "api/v1" in resp.url:
                try:
                    data = resp.json()
                    captured_payloads.append(data)
                except Exception:
                    pass

        page.on("response", _on_response)
        response = page.goto(url.strip(), wait_until="domcontentloaded", timeout=45_000)
        if response is not None and response.status == 429:
            page.wait_for_timeout(_retry_after_seconds(response.headers.get("retry-after")) * 1000)
            response = page.reload(wait_until="domcontentloaded", timeout=45_000)
            if response is not None and response.status == 429:
                raise RuntimeError(
                    "Threads đang giới hạn truy cập (HTTP 429). Hãy tạm dừng rồi thử lại sau; "
                    "nếu dùng tài khoản, hãy đăng nhập Threads trong ứng dụng."
                )
        page.wait_for_timeout(2500)

        # Scroll 3 times to load additional comment threads
        for _ in range(3):
            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(900)

        # Extract embedded Relay/SJS JSON scripts from HTML
        scripts_json = page.evaluate(
            """() => Array.from(document.querySelectorAll('script[type="application/json"]'))
                        .map(s => s.textContent).filter(Boolean)"""
        )
        for raw_s in scripts_json:
            if "thread_items" in raw_s or "text_post_app_info" in raw_s:
                try:
                    captured_payloads.append(json.loads(raw_s))
                except Exception:
                    pass

        dom_fallback = _extract_dom_fallback(page)
        resolved_url = page.url
        ctx.close()

    posts = _collect_post_objects(captured_payloads)
    if not posts and dom_fallback:
        posts = dom_fallback

    if not posts:
        raise RuntimeError("Không đọc được nội dung bài viết Threads. Hãy kiểm tra link hoặc bấm Đăng nhập Threads.")

    # Network replies can arrive before the SSR root post. Match its identity,
    # never response order or username (the author can have several posts).
    post_url = resolved_url if "/post/" in urlsplit(resolved_url).path else url
    root = _find_root_post(posts, post_url)
    if root is None:
        root = _find_root_post(dom_fallback, post_url)
    if root is None:
        raise RuntimeError(
            "Không xác định được bài viết gốc theo link Threads. "
            "Hãy kiểm tra link hoặc bấm Đăng nhập Threads rồi thử lại."
        )
    replies = [post for post in posts if post is not root]
    filtered = _select_comments(root, replies, comment_mode=comment_mode, max_comments=max_comments)

    all_items = [root, *filtered]
    segments: list[SegmentItem] = []
    for idx, item in enumerate(all_items):
        seg_id = "root" if idx == 0 else f"cmt_{idx:02d}"
        avatar_local = _download_asset(item.get("avatar_url", ""), media_cache_dir, f"{seg_id}_avatar")
        img_locals: list[str] = []
        image_urls = item.get("image_urls", [])[:1]
        for img_i, img_url in enumerate(image_urls):
            local_p = _download_asset(img_url, media_cache_dir, f"{seg_id}_img_{img_i}")
            if local_p:
                img_locals.append(local_p)
        video_locals: list[str] = []
        for video_i, video_url in enumerate(item.get("video_urls", [])[:2]):
            local_p = _download_asset(
                video_url, media_cache_dir, f"{seg_id}_video_{video_i}", default_ext=".mp4",
            )
            if local_p:
                video_locals.append(local_p)

        segments.append(
            SegmentItem(
                seg_id=seg_id,
                is_root_post=(idx == 0),
                username=item.get("username", "threads_user"),
                avatar_url=item.get("avatar_url", ""),
                avatar_local=avatar_local,
                raw_text=item.get("text", "").strip(),
                spoken_text=item.get("text", "").strip(),
                image_urls=image_urls,
                image_locals=img_locals,
                video_urls=item.get("video_urls", []),
                video_locals=video_locals,
                likes=int(item.get("likes", 0)),
                replies=int(item.get("replies", 0)),
                reposts=int(item.get("reposts", 0)),
            )
        )

    slug = _make_slug(root.get("text", "") or root.get("username", "threads"))
    return slug, segments


def parse_manual_script(raw_script: str) -> tuple[str, list[SegmentItem]]:
    """Turn user-entered blocks (separated by blank lines or `---`) into SegmentItems."""
    blocks = [b.strip() for b in re.split(r"\n\s*---+\s*\n|\n\s*\n", raw_script.strip()) if b.strip()]
    if not blocks:
        raise ValueError("Nội dung kịch bản trống.")

    segments: list[SegmentItem] = []
    for idx, blk in enumerate(blocks):
        username = "tac_gia_threads" if idx == 0 else f"nguoi_dung_{idx:02d}"
        likes = max(50, 2400 // (idx + 1))
        text = blk
        # Support optional `@username: content` prefix
        m = re.match(r"^@?([a-zA-Z0-9._]{2,30})\s*\|\s*(\d+)\s*:\s*(.+)$", blk, re.DOTALL)
        if m:
            username, likes_s, text = m.group(1), m.group(2), m.group(3).strip()
            likes = int(likes_s)
        else:
            m2 = re.match(r"^@([a-zA-Z0-9._]{2,30})\s*:\s*(.+)$", blk, re.DOTALL)
            if m2:
                username, text = m2.group(1), m2.group(2).strip()

        segments.append(
            SegmentItem(
                seg_id="root" if idx == 0 else f"cmt_{idx:02d}",
                is_root_post=(idx == 0),
                username=username,
                raw_text=text,
                spoken_text=text,
                likes=likes,
                replies=max(2, likes // 35),
                reposts=max(1, likes // 18),
            )
        )
    return _make_slug(segments[0].raw_text), segments


def sample_video1_script() -> str:
    """Exact viral Vietnamese words thread from Video 1 for instant 1-click benchmarking."""
    return (
        '@yumemikawa | 7800: Có ai thích từ “nức nở” trong tiếng Việt giống mình không. Đối với mình đây là từ mình thích nhất. '
        "Nó rất đặc biệt và mình ko tìm đc bất cứ từ nước ngoài nào cho mình cảm giác giống nó hết\n\n"
        '@threednatam_ | 1100: Từ tiếng Việt mình thích nhất là chữ “thương”. Trong tiếng Anh dù từ nào đi nữa nó cũng không trọn gói được cái tình và cái ý của chữ “thương”.\n\n'
        '@griffin.jinbe.67 | 1000: với t thì là từ “thổn thức”, nó diễn tả cảm xúc dâng trào, gần như nức nở nhưng lại lặng im trong lòng.\n\n'
        '@putimain | 565: tui thích từ dỗi nữa =)))) kiểu chẳng tìm được cái từ nào ở nc bạn mang cái nghĩa nũng nịu nnay\n\n'
        '@motchaucay | 410: tôi lại ấn tượng với từ “lả lơi” 😍 nói chung khả năng biểu đạt của tiếng Việt quá đỉnh, chỉ một từ ngữ nhỏ bé, khi đọc lên đã gợi bao nhiêu hình dung\n\n'
        '@mem_tra_can | 233: của tui là “thanh” tui có cảm giác nó sạch mà nó mát vl :)))'
    )


def _collect_post_objects(payloads: list[Any]) -> list[dict[str, Any]]:
    seen_pks: set[str] = set()
    extracted: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if "post" in node and isinstance(node["post"], dict):
                _try_parse_post(node["post"])
            elif "user" in node and ("caption" in node or "text_post_app_info" in node):
                _try_parse_post(node)
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for elem in node:
                _walk(elem)

    def _try_parse_post(p: dict[str, Any]) -> None:
        pk = str(p.get("pk") or p.get("id") or "").split("_", 1)[0]
        code = p.get("code") or p.get("shortcode") or ""
        user = p.get("user") or {}
        username = user.get("username") or ""
        caption = p.get("caption") or {}
        text = caption.get("text") if isinstance(caption, dict) else ""
        if not text:
            # Try text_fragments
            frags = (((p.get("text_post_app_info") or {}).get("text_fragments") or {}).get("fragments") or [])
            text = "".join(f.get("plaintext", "") for f in frags if isinstance(f, dict))
        text = (text or "").strip()
        images = _extract_post_images(p)
        videos = _extract_post_videos(p)
        if not username or (not text and not images and not videos):
            return
        dedup_key = pk or code or f"{username}:{text[:50]}"
        if dedup_key in seen_pks:
            return
        seen_pks.add(dedup_key)

        info = p.get("text_post_app_info") or {}
        extracted.append(
            {
                "pk": pk,
                "code": code,
                "username": username,
                "avatar_url": user.get("profile_pic_url") or "",
                "text": text,
                "image_urls": images,
                "video_urls": videos,
                "likes": int(p.get("like_count") or 0),
                "replies": int(info.get("direct_reply_count") or 0),
                "reposts": int((info.get("repost_count") or 0) + (info.get("quote_count") or 0)),
            }
        )

    for payload in payloads:
        _walk(payload)
    return extracted


def _find_root_post(posts: list[dict[str, Any]], url: str) -> dict[str, Any] | None:
    match = re.search(r"/post/([A-Za-z0-9_-]+)(?:/|$)", urlsplit(url.strip()).path)
    if not match:
        return None
    code = match.group(1)
    for post in posts:
        if post.get("code") == code:
            return post

    # Some payloads only expose the numeric media ID, encoded in the URL using
    # Instagram's URL-safe base64 alphabet (without padding).
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    media_id = 0
    for char in code:
        media_id = media_id * 64 + alphabet.index(char)
    for post in posts:
        if str(post.get("pk") or "").split("_", 1)[0] == str(media_id):
            return post
    return None


def _extract_post_images(p: dict[str, Any]) -> list[str]:
    carousel = p.get("carousel_media") or []
    candidates_containers = carousel if carousel else [p]
    for item in candidates_containers:
        if not isinstance(item, dict):
            continue
        # Skip video thumbnails if video_versions exist? Still useful if post is image meme
        img_v2 = (item.get("image_versions2") or {}).get("candidates") or []
        if img_v2 and isinstance(img_v2[0], dict) and img_v2[0].get("url"):
            if not item.get("video_versions"):
                # Threads carousels can contain many images; the studio only
                # uses the first actual image from each post.
                return [str(img_v2[0]["url"])]
    return []


def _extract_post_videos(p: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    carousel = p.get("carousel_media") or []
    for item in (carousel if carousel else [p]):
        if not isinstance(item, dict):
            continue
        for version in item.get("video_versions") or []:
            if isinstance(version, dict) and version.get("url"):
                url = str(version["url"])
                if url not in urls:
                    urls.append(url)
                break
    return urls


def _extract_dom_fallback(page) -> list[dict[str, Any]]:
    try:
        return page.evaluate(
            """() => {
                const results = [];
                const articles = document.querySelectorAll('[data-pressable-container="true"]');
                articles.forEach((el) => {
                    const userLink = el.querySelector('a[href^="/@"]');
                    if (!userLink) return;
                    const username = userLink.getAttribute('href').replace('/@', '').split('/')[0];
                    const postLink = Array.from(el.querySelectorAll('a[href*="/post/"]'))
                        .find(a => new URL(a.href).pathname.startsWith('/@' + username + '/post/'));
                    const postMatch = postLink && new URL(postLink.href).pathname.match(/[/]post[/]([A-Za-z0-9_-]+)/);
                    if (!postMatch) return;
                    const avatarImg = el.querySelector('img[alt*="profile"], img');
                    const video = el.querySelector('video');
                    const spans = Array.from(el.querySelectorAll('span[dir="auto"]'))
                        .map(s => s.innerText.trim())
                        .filter(t => t && t !== username && !/^[0-9.,KMB]+$/.test(t) && t.length > 2);
                    const text = spans.join('\\n').trim();
                    if (username && (text || video)) {
                        results.push({
                            code: postMatch[1],
                            username,
                            avatar_url: avatarImg ? avatarImg.src : '',
                            text,
                            image_urls: [],
                            video_urls: video && (video.currentSrc || video.src) && !(video.currentSrc || video.src).startsWith('blob:')
                                ? [video.currentSrc || video.src] : [],
                            likes: 0,
                            replies: 0,
                            reposts: 0
                        });
                    }
                });
                return results;
            }"""
        )
    except Exception:
        return []


def _select_comments(
    root: dict[str, Any],
    replies: list[dict[str, Any]],
    *,
    comment_mode: str,
    max_comments: int,
) -> list[dict[str, Any]]:
    author = root.get("username", "")
    clean: list[dict[str, Any]] = []
    for r in replies:
        txt = r.get("text", "")
        if r.get("username") != author and is_spam_comment(txt):
            continue
        if not txt and not r.get("image_urls") and not r.get("video_urls"):
            continue
        clean.append(r)

    if comment_mode == CommentMode.AUTHOR_ONLY.value:
        # Keep chronological order for multi-part author storytelling!
        author_items = [r for r in clean if r.get("username") == author]
        return author_items[:max_comments]

    if comment_mode == CommentMode.TOP_LIKES_NO_AUTHOR.value:
        others = [r for r in clean if r.get("username") != author]
        others.sort(key=lambda x: int(x.get("likes", 0)), reverse=True)
        return others[:max_comments]

    # TOP_LIKES_WITH_AUTHOR
    clean.sort(key=lambda x: int(x.get("likes", 0)), reverse=True)
    return clean[:max_comments]


def _download_asset(url: str, cache_dir: Path, prefix: str, *, default_ext: str = "") -> str:
    if not url or not url.startswith("http"):
        return ""
    lower_path = urlsplit(url).path.lower()
    ext = next(
        (suffix for suffix in (".mp4", ".mov", ".webm", ".png", ".jpg", ".jpeg") if lower_path.endswith(suffix)),
        default_ext or ".jpg",
    )
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
    dest = cache_dir / f"{prefix}_{digest}{ext}"
    if dest.exists() and dest.stat().st_size > 100:
        return str(dest)
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.threads.com/"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            dest.write_bytes(resp.read())
        return str(dest)
    except Exception:
        return ""


def _make_slug(text: str) -> str:
    words = re.findall(r"[a-zA-Z0-9à-ỹÀ-ỸđĐ]+", text.lower())[:4]
    if not words:
        return "threads_video"
    raw = "_".join(words)
    # Transliterate Vietnamese accents for clean MP4 filenames (like giamsuc.mp4 in Video 2)
    vi_map = str.maketrans(
        "àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ",
        "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd",
    )
    slug = re.sub(r"[^a-z0-9_]", "", raw.translate(vi_map))
    return slug[:32] or "threads_video"

