import re
import json
import asyncio
import datetime
from typing import List, Dict, Any, Optional, Callable
from bs4 import BeautifulSoup
import httpx

from app.scrapers.base import BaseScraper
from app.models import ArticleItem
from app.cleaners.html_cleaner import clean_html_content
from app.config import DEFAULT_HEADERS
from app.core.zhihu_auth import get_saved_zhihu_cookies


def _created_timestamp(item: Dict[str, Any]) -> int:
    value = item.get("created") or item.get("created_time") or item.get("createdTime") or 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _format_zhihu_timestamp(value: Any) -> str:
    try:
        timestamp = int(value or 0)
        if timestamp <= 0:
            return ""
        return datetime.datetime.fromtimestamp(
            timestamp, datetime.timezone(datetime.timedelta(hours=8))
        ).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _resolve_author_sync(url: str, cookies: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """在工作线程中同步解析单篇文章作者"""
    import time
    from playwright.sync_api import sync_playwright
    
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="msedge", headless=True, args=['--disable-blink-features=AutomationControlled'])
            except Exception:
                browser = p.chromium.launch(headless=True, args=['--disable-blink-features=AutomationControlled'])
                
            context = browser.new_context(
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0'
            )
            
            if cookies:
                cookie_objs = [{"name": k, "value": v, "domain": ".zhihu.com", "path": "/"} for k, v in cookies.items()]
                context.add_cookies(cookie_objs)
            else:
                context.add_cookies([
                    {"name": "d_c0", "value": "AGCYyO_uBxqPTv1-XpL4_4h3f8s9a0b1c2d=", "domain": ".zhihu.com", "path": "/"},
                    {"name": "_zap", "value": "81f18579-9943-4dc7-a7eb-079ce2fbe0ab", "domain": ".zhihu.com", "path": "/"}
                ])
                
            page = context.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', { get: () => undefined });")
            
            page.goto(url, wait_until="domcontentloaded", timeout=20000)
            time.sleep(1.5)
            
            author_data = page.evaluate('''() => {
                let name = '';
                let urlToken = '';
                
                // 1. 从文章/回答数据中提取精准作者 (防止误匹配当前登录用户)
                const initialData = document.querySelector('#js-initialData');
                if (initialData) {
                    try {
                        const state = JSON.parse(initialData.innerText);
                        const articles = state.initialState?.entities?.articles || {};
                        const keys = Object.keys(articles);
                        if (keys.length > 0) {
                            const art = articles[keys[0]];
                            if (art && art.author) {
                                name = art.author.name || '';
                                urlToken = art.author.urlToken || '';
                            }
                        }
                        
                        if (!urlToken) {
                            const answers = state.initialState?.entities?.answers || {};
                            const ansKeys = Object.keys(answers);
                            if (ansKeys.length > 0) {
                                const ans = answers[ansKeys[0]];
                                if (ans && ans.author) {
                                    name = ans.author.name || '';
                                    urlToken = ans.author.urlToken || '';
                                }
                            }
                        }
                    } catch(e) {}
                }
                
                // 2. 查找 DOM 作者链接
                if (!urlToken) {
                    const authorLink = document.querySelector('.AuthorInfo-name a, a.UserLink-link, .Post-Author a, a[href*="/people/"]');
                    if (authorLink) {
                        name = authorLink.innerText.trim();
                        const href = authorLink.href;
                        const m = href.match(/zhihu\\.com\\/people\\/([^\\/\\?#]+)/);
                        if (m) urlToken = m[1];
                    }
                }
                
                if (!name) {
                    const fallbackNameEl = document.querySelector('.AuthorInfo-name, .UserLink, .Post-Author, [itemprop="name"]');
                    if (fallbackNameEl) name = fallbackNameEl.innerText.trim();
                }
                if (!name && urlToken) name = urlToken;
                
                return urlToken ? { name, url_token: urlToken } : null;
            }''')
            
            browser.close()
            return author_data
    except Exception as e:
        print(f"溯源博主信息异常: {e}")
        return None

def _parse_count(s: str) -> int:
    """把知乎展示的'1.2万 / 8,634 / 3k'这类数字文本解析成整数，失败返回 0"""
    s = (s or "").strip().replace(",", "").replace(" ", "")
    m = re.match(r"^([\d.]+)([万亿kKwWmM]?)$", s)
    if not m:
        return 0
    mult = {"万": 10000, "w": 10000, "W": 10000, "k": 1000, "K": 1000,
            "m": 1000000, "M": 1000000, "亿": 100000000}.get(m.group(2), 1)
    try:
        return int(float(m.group(1)) * mult)
    except ValueError:
        return 0

def _scrape_user_all_content_sync(url_token: str, author_name: str, cookies: Optional[Dict[str, str]], max_articles: Optional[int], target_fallback_url: str, is_direct_article: bool, progress_callback: Optional[Callable[[str, int, int], None]] = None, content_types: Optional[set] = None) -> tuple:
    """在工作线程中同步抓取博主全部回答与专栏文章
    返回 (文章列表, 警告列表)：警告列表非空说明本次列表可能不完整（如被登录墙截断）
    content_types：勾选的抓取类型子集 (articles/answers/pins)，None/空表示全量"""
    import time
    from playwright.sync_api import sync_playwright

    valid_types = {"articles", "answers", "pins"}
    selected_types = {t for t in (content_types or []) if t in valid_types} or valid_types

    all_articles: List[Dict[str, str]] = []
    seen_urls = set()
    warnings: List[str] = []  # 完整性警告，最终透传到前端展示给用户
    declared: Dict[str, str] = {}  # 博主主页声明的总篇数（回答/文章），抓取后比对用

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="msedge", headless=True, args=['--disable-blink-features=AutomationControlled'])
            except Exception:
                browser = p.chromium.launch(headless=True, args=['--disable-blink-features=AutomationControlled'])

            context = browser.new_context(
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0',
                viewport={'width': 1280, 'height': 900}
            )

            if cookies:
                cookie_objs = [{"name": k, "value": v, "domain": ".zhihu.com", "path": "/"} for k, v in cookies.items()]
                context.add_cookies(cookie_objs)
            else:
                context.add_cookies([
                    {"name": "d_c0", "value": "AGCYyO_uBxqPTv1-XpL4_4h3f8s9a0b1c2d=", "domain": ".zhihu.com", "path": "/"},
                    {"name": "_zap", "value": "81f18579-9943-4dc7-a7eb-079ce2fbe0ab", "domain": ".zhihu.com", "path": "/"}
                ])

            page = context.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', { get: () => undefined });")

            created_times: Dict[str, int] = {}

            def _capture_list_response(response):
                if "/api/v4/members/" not in response.url or not re.search(r"/(?:articles|answers|pins)(?:\?|$)", response.url):
                    return
                try:
                    for item in (response.json() or {}).get("data", []):
                        item_id = item.get("id")
                        timestamp = _created_timestamp(item)
                        if item_id and timestamp:
                            created_times[str(item_id)] = timestamp
                except Exception:
                    pass

            page.on("response", _capture_list_response)

            # 先加载博主主页，激活浏览器会话与安全签名。
            # 注意：知乎首页加载完还会触发一次客户端整页刷新（会话激活），
            # 盲睡 1.5 秒常正好撞上刷新中途——此时 document.body 为 null、
            # 任何 evaluate 都会以 "context destroyed" 炸掉整个抓取，
            # 因此这里等 body 真正稳定存在再继续（超时兜底 10 秒）。
            page.goto(f"https://www.zhihu.com/people/{url_token}", wait_until="domcontentloaded", timeout=25000)
            try:
                page.wait_for_function(
                    "() => document.body && document.body.innerText.length > 20",
                    timeout=10000
                )
                time.sleep(1.0)
            except Exception:
                time.sleep(1.5)

            # 读取博主主页声明的总篇数（如"回答 295 / 文章 44"），抓取完成后用于
            # 比对列表是否加载完整。注意：新版知乎把数字直接放在主页 Tab 栏上
            # （回答 295 / 文章 44），旧版的右侧数字板（NumberBoard）现在只剩
            # "关注了/关注者"，所以两种位置都要读、互相兜底。
            # 它只服务于完整性提示，绝不能因为读取失败而报废整个抓取。
            declared: Dict[str, str] = {}
            try:
                declared = page.evaluate('''() => {
                const out = {};
                document.querySelectorAll('a[href*="/answers"], a[href*="/posts"], a[href*="/pins"]').forEach(a => {
                    const href = a.href || '';
                    const t = (a.innerText || '').replace(/\\s+/g, ' ').trim();
                    let key = null;
                    if (/\\/answers\\b/.test(href)) key = '回答';
                    else if (/\\/posts\\b/.test(href)) key = '文章';
                    else if (/\\/pins\\b/.test(href)) key = '想法';
                    if (!key) return;
                    // Tab 文本形如"回答 295"，取末尾的数字部分
                    const m = t.match(/([\\d.,]+\\s*[万亿kKwW]?)\\s*$/);
                    if (m && parseInt(m[1], 10) > 0) out[key] = m[1].trim();
                });
                document.querySelectorAll('.NumberBoard-item').forEach(item => {
                    const nameEl = item.querySelector('.NumberBoard-itemName');
                    const valueEl = item.querySelector('.NumberBoard-itemValue');
                    if (nameEl && valueEl) {
                        const nm = nameEl.innerText.trim();
                        if (!(nm in out)) out[nm] = valueEl.innerText.trim();
                    }
                });
                return out;
            }''') or {}
            except Exception as _declared_e:
                print(f"[知乎] 读取主页声明篇数失败（不影响抓取）: {_declared_e}")

            # ==========================================================
            # 步骤 1: 全量抓取博主「文章」Tab（模拟真人浏览，滚动加载）
            # 说明：知乎已收紧 members 接口的签名校验（自行拼 API 的 fetch
            # 会返回 403），因此改为驱动页面 Tab 滚动加载，数据由知乎自己
            # 签好名的请求返回，稳定且不易触发风控
            # ==========================================================

            # 通用 JS：从当前页面的卡片 DOM 中解析出文章/回答/想法条目
            # 注意：想法链接 /pin/{id} 不命中 a[href*="/p/"]（"pin" 的 p 后面是
            # 字母 i 而非斜杠），必须单独加 a[href*="/pin/"] 选择器才能被选中
            extract_js = '''() => {
                const out = {};
                document.querySelectorAll('.List-item, .Card').forEach(card => {
                    const a = card.querySelector('a[href*="/p/"], a[href*="/answer/"], a[href*="/pin/"]');
                    if (!a) return;
                    const href = a.href || '';
                    const t = (a.innerText || '').trim();
                    let type = null;
                    if (/zhihu\\.com\\/pin\\/\\d+/.test(href)) type = 'pin';
                    else if (/zhihu\\.com\\/p\\/\\d+/.test(href)) type = 'article';
                    else if (/question\\/\\d+\\/answer\\/\\d+/.test(href)) type = 'answer';
                    if (!type) return;
                    // 文章/回答维持旧的"链接必须有文本"过滤（排除无效卡片）；
                    // 想法的链接文本是时间文字、且我们不留标题，不做此限制
                    if (type !== 'pin' && !t) return;
                    let timestamp = 0;
                    try {
                        const initial = document.querySelector('#js-initialData');
                        const state = initial ? JSON.parse(initial.innerText) : null;
                        const entities = state?.initialState?.entities || {};
                        const pathParts = href.split('/');
                        const idIndex = pathParts.findIndex(part => part === 'p' || part === 'answer' || part === 'pin');
                        const entityId = idIndex >= 0 ? pathParts[idIndex + 1] : '';
                        const group = type === 'article' ? entities.articles : (type === 'answer' ? entities.answers : entities.pins);
                        const entity = entityId && group ? group[entityId] : null;
                        timestamp = entity?.created || entity?.created_time || entity?.createdTime || 0;
                    } catch(e) {}
                    const timeEl = card.querySelector('.ContentItem-time');
                    // 想法卡片没有标题（链接本身就是"发布于 xx"的时间文字），
                    // 从卡片的折叠正文里取第一句作为标题，让检索清单阶段就能
                    // 显示可读文字而不是"想法_ID"占位符（详情阶段会用全文首行覆盖）
                    let pinTitle = '';
                    if (type === 'pin') {
                        const rich = card.querySelector('.RichContent-inner .RichText, .RichText');
                        if (rich) {
                            const lines = (rich.innerText || '').split('\\n')
                                .map(s => s.trim())
                                .filter(s => s && !/^(展开|收起|阅读全文|收起全文)$/.test(s));
                            if (lines.length) pinTitle = lines[0];
                        }
                    }
                    // 赞同数：从卡片操作栏的 VoteButton 解析（"赞同 128" / "赞同 1.2 万"）。
                    // 按钮存在但没有数字 = 0 赞；按钮不存在（该版式无互动栏）= null，
                    // 排序时 null 与 0 一起沉底且不影响原顺序
                    const voteEl = card.querySelector('.VoteButton--T, .VoteButton');
                    let votes = null;
                    if (voteEl) {
                        const vm = (voteEl.innerText || '').replace(/,/g, '').match(/(\\d+(?:\\.\\d+)?)\\s*(万)?/);
                        votes = vm ? Math.round(parseFloat(vm[1]) * (vm[2] === '万' ? 10000 : 1)) : 0;
                    }
                    out[href] = { url: href, title: type === 'pin' ? pinTitle : t, type: type, time: timeEl ? (timeEl.innerText || '').trim() : '', timestamp: timestamp, votes: votes };
                });
                return Object.values(out);
            }'''

            def _extract_time(raw_text):
                """从「发布于 2026-09-08 22:45:49」这类文本里提取时间字符串"""
                raw_text = re.sub(r"编辑于\s*\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?", "", raw_text or "")
                m = re.search(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?", raw_text)
                return m.group(0).replace("T", " ") if m else ""

            def _item_publish_time(item, item_id):
                return (
                    _format_zhihu_timestamp(created_times.get(str(item_id)))
                    or _format_zhihu_timestamp(item.get("timestamp"))
                    or _extract_time(item.get("time"))
                )

            def _norm_article_url(u):
                """统一文章 URL 主机名：www.zhihu.com/p/x 与 zhuanlan.zhihu.com/p/x 视为同一篇"""
                return re.sub(r"^https?://(?:www\.)?zhihu\.com/p/", "https://zhuanlan.zhihu.com/p/", u or "")

            # 轻量计数 JS：_wait_load 每 0.5 秒轮询一次条目数，绝不能跑全量
            # extract_js——它会对页面所有卡片逐个读 innerText（强制排版），
            # 六千张卡片时单次轮询就要数十秒，滚动采集整体二次方劣化直至假死。
            # 这里只取选择器命中数（不触碰 innerText），仅供稳定性判断
            count_js_by_type = {
                "article": "document.querySelectorAll('a[href*=\"/p/\"]').length",
                "answer": "document.querySelectorAll('a[href*=\"/answer/\"]').length",
                "pin": "document.querySelectorAll('a[href*=\"/pin/\"]').length"
            }

            def _count_items(expected_type):
                """统计当前页面 DOM 中指定类型（文章/回答/想法）的条目数量"""
                try:
                    return page.evaluate(count_js_by_type.get(expected_type, "0")) or 0
                except Exception:
                    return 0

            def _detect_wall():
                """检测知乎是否弹出登录墙或安全验证（触发后页面不会再返回新数据）。
                返回 'login'（登录墙）/ 'captcha'（风控验证）/ ''（正常）。
                页面跳转中途 evaluate 可能抛 context destroyed，视为正常等下一轮"""
                try:
                    return page.evaluate('''() => {
                    // 页面可能正处于跳转中途（document.body 为 null），
                    // 此时任何 DOM 判断都无意义，直接按"正常"处理等下一轮再检
                    if (!document.body) return '';
                    // 强信号 1：整页被重定向到 unhuman 安全验证页
                    // （这是知乎把服务器 IP 拉黑的标志，出现即代表游客通道已废）
                    if (/zhihu\\.com\\/account\\/unhuman/.test(location.href)) return 'captcha';
                    // 强信号 2：整页被重定向到登录页（游客被强制要求登录）
                    if (/zhihu\\.com\\/signin($|\\?)/.test(location.href)) return 'login';
                    // 强信号 3：页面标题变成"安全验证"
                    if (document.title.includes('安全验证')) return 'captcha';
                    // 弱信号：登录弹窗出现（只有 Modal 弹窗容器里出现"登录/扫码"才算，
                    // 页面顶部导航常驻的"登录"按钮不算，避免误报）
                    const modal = document.querySelector('.Modal-wrapper, [role="dialog"]');
                    if (modal && /登录|扫码/.test(modal.innerText || '')) return 'login';
                    if (/安全验证|系统监测到异常/.test(document.body.innerText || '')) return 'captcha';
                    return '';
                }''') or ""
                except Exception:
                    return ""

            def _wait_load(expected_type, timeout_s=8.0):
                """滚动后的智能等待：知乎加载下一批数据经常超过 1 秒（尤其服务器
                IP 被限流时），固定 sleep(1.0) 会误判"没有更多"提前收工。
                这里每 0.5 秒数一次条目，数量还在变就继续等；
                连续 1 秒数量不变（加载完成）或超过 timeout 秒（兜底）即结束"""
                stable = 0
                waited = 0.0
                last = _count_items(expected_type)
                while waited < timeout_s and stable < 2:
                    time.sleep(0.5)
                    waited += 0.5
                    cur = _count_items(expected_type)
                    stable = stable + 1 if cur == last else 0
                    last = cur
                return last

            def _scroll_collect(expected_type):
                """在当前 Tab 页反复滚动直到连续 5 轮无新内容，
                返回 (该类型的条目列表, 墙类型)；墙类型非空说明是被登录墙/验证截断"""
                stable_rounds = 0
                last_count = 0
                items = []
                wall_type = ""
                type_label = {"article": "文章", "answer": "回答", "pin": "想法"}.get(expected_type, "内容")
                while stable_rounds < 5:
                    if max_articles and len(all_articles) >= max_articles:
                        break
                    # 滚动前先检测登录墙/验证码：弹了就不再白滚，立即止损
                    wall = _detect_wall()
                    if wall:
                        wall_type = wall
                        break
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    # 智能等待知乎把下一批数据真正渲染出来（最多 8 秒）
                    _wait_load(expected_type)
                    try:
                        raw = page.evaluate(extract_js) or []
                    except Exception:
                        # 页面跳转中途 evaluate 会炸（context destroyed / body 为 null），
                        # 本轮按空处理，下一轮滚动会重试，绝不能让单次异常报废整个抓取
                        raw = []
                    items = [r for r in raw if r.get("type") == expected_type]
                    if progress_callback:
                        # 进度计数 = 已入库的 + 当前类型滚动中已发现的。
                        # 旧版只传 len(all_articles)，而条目要等滚动全部结束才入库，
                        # 导致整个滚动期间"已检索"恒为 0，用户必然以为卡死了
                        progress_callback(f"正在滚动加载博主【{author_name}】的{type_label} (已发现 {len(items)} 条)...", len(all_articles) + len(items), 0)
                    if len(items) == last_count:
                        stable_rounds += 1
                    else:
                        stable_rounds = 0
                        last_count = len(items)
                return items, wall_type

            # 主页加载后立即做风控/登录墙强检测：如果整页已被重定向到安全验证页
            # 或登录页（服务器 IP 被知乎拉黑的标志），后续滚动必然空手而归，
            # 直接快速失败并告知用户解法，避免白跑滚动流程（还会进一步加重风控）
            # 注意：必须放在 _detect_wall 等闭包函数定义之后，否则会触发
            # "referenced before assignment" 作用域错误
            main_wall = _detect_wall()
            # 是否携带了有效登录态：决定墙类警告的文案方向（引导登录 vs 引导换网/重试）
            has_zc0 = bool(cookies and cookies.get("z_c0"))
            if main_wall in ("captcha", "login"):
                # 提示必须区分登录态：用户明明已扫码登录时，"请去登录"的旧文案
                # 会把排查方向带偏（真实原因是知乎对无头浏览器/IP 的风控）
                has_zc0 = bool(cookies and cookies.get("z_c0"))
                if main_wall == "captcha":
                    if has_zc0:
                        warnings.append(
                            "⚠️ 已携带你的知乎登录态抓取，但仍被知乎安全验证拦截（知乎识别出了自动化浏览器或当前 IP 风控等级高）。"
                            "建议：稍等 10 分钟后再试；或重启软件换个时间段抓；若反复出现请更换网络（如手机热点）后重试。"
                        )
                        if progress_callback:
                            progress_callback("⚠️ 登录态已传入但仍被知乎风控拦截，请稍后重试或更换网络", 0, 0)
                    else:
                        warnings.append(
                            "⚠️ 当前 IP 被知乎安全验证/风控拦截，游客通道无法继续。"
                            "请在工作台「设置」中通过浏览器扩展同步已在浏览器登录的知乎 Cookie，或直接扫码登录知乎后重试。"
                        )
                        if progress_callback:
                            progress_callback("⚠️ 当前 IP 被知乎风控拦截，请在设置中同步 Cookie 或扫码登录后重试", 0, 0)
                else:
                    if has_zc0:
                        warnings.append(
                            "⚠️ 已携带你的知乎登录态抓取，但知乎仍要求安全验证（登录态可能已过期或被风控）。"
                            "请退出知乎登录后重新扫码，或稍后再试。"
                        )
                        if progress_callback:
                            progress_callback("⚠️ 登录态疑似失效/被风控，请重新扫码登录后重试", 0, 0)
                    else:
                        warnings.append(
                            "⚠️ 当前未检测到有效的知乎登录凭证 (z_c0)，知乎拒绝了主页访问。"
                            "如果你已安装同步扩展，请确认在同一浏览器里已登录 zhihu.com 且扩展正常同步；"
                            "也可以在工作台「设置」中扫码登录或手动粘贴 Cookie 后重试。"
                        )
                        if progress_callback:
                            progress_callback("⚠️ 知乎登录凭证缺失，请在设置中同步/扫码/手动 Cookie 后重试", 0, 0)
                print(f"[知乎] 主页阶段即检测到{'安全验证(风控)' if main_wall == 'captcha' else '登录墙'}，快速失败跳过滚动抓取")
                browser.close()
                return all_articles, warnings, None

            # 打开「文章」Tab 并滚动采集（未勾选文章类型则整体跳过）
            posts_items, wall_posts = [], ""
            if "articles" in selected_types:
                try:
                    page.goto(f"https://www.zhihu.com/people/{url_token}/posts", wait_until="domcontentloaded", timeout=25000)
                    time.sleep(2.0)
                except Exception:
                    pass
                posts_items, wall_posts = _scroll_collect("article")
            if wall_posts:
                # 被登录墙/风控截断：如实告知用户列表不完整，而不是静默导出一部分
                wall_label = "登录墙（知乎要求登录）" if wall_posts == "login" else "安全验证（知乎风控）"
                wall_hint = ("登录态可能已过期或被风控，请退出后重新扫码登录再试" if has_zc0
                             else "建议在设置中同步/扫码知乎 Cookie 后重试") if wall_posts == "login" else "建议稍后重试，或降低抓取频率"
                warnings.append(f"⚠️ 文章列表被知乎{wall_label}截断，只加载到 {len(posts_items)} 篇，{wall_hint}")
                if progress_callback:
                    progress_callback(f"⚠️ 文章列表被知乎{wall_label}截断，只加载到 {len(posts_items)} 篇...", len(all_articles), 0)
            for r in posts_items:
                u = r.get("url") or ""
                if u in seen_urls:
                    continue
                if max_articles and len(all_articles) >= max_articles:
                    break
                seen_urls.add(u)
                art_id = u.rstrip("/").split("/")[-1]
                all_articles.append({
                    "id": art_id or u,
                    "url": u,
                    "title": "【文章】" + (r.get("title") or f"知乎文章_{art_id}"),
                    "publish_time": _item_publish_time(r, art_id),
                    "content_html": "",
                    "excerpt": "",
                    "like_count": r.get("votes"),
                    "content_type": "article",  # article 普通知乎文章 / 后续步骤会升级为专栏文章
                    "column_title": None
                })

            # ==========================================================
            # 步骤 2: 全量抓取博主历史回答（同样滚动「回答」Tab 采集，未勾选则跳过）
            # ==========================================================
            answer_items, wall_answers = [], ""
            if "answers" in selected_types:
                try:
                    page.goto(f"https://www.zhihu.com/people/{url_token}/answers", wait_until="domcontentloaded", timeout=25000)
                    time.sleep(2.0)
                except Exception:
                    pass
                answer_items, wall_answers = _scroll_collect("answer")
            if wall_answers:
                # 被登录墙/风控截断：如实告知用户列表不完整，而不是静默导出一部分
                wall_label = "登录墙（知乎要求登录）" if wall_answers == "login" else "安全验证（知乎风控）"
                wall_hint = ("登录态可能已过期或被风控，请退出后重新扫码登录再试" if has_zc0
                             else "建议在设置中同步/扫码知乎 Cookie 后重试") if wall_answers == "login" else "建议稍后重试，或降低抓取频率"
                warnings.append(f"⚠️ 回答列表被知乎{wall_label}截断，只加载到 {len(answer_items)} 篇，{wall_hint}")
                if progress_callback:
                    progress_callback(f"⚠️ 回答列表被知乎{wall_label}截断，只加载到 {len(answer_items)} 篇...", len(all_articles), 0)
            for r in answer_items:
                u = r.get("url") or ""
                if u in seen_urls:
                    continue
                if max_articles and len(all_articles) >= max_articles:
                    break
                seen_urls.add(u)
                ans_id = u.rstrip("/").split("/")[-1]
                all_articles.append({
                    "id": ans_id or u,
                    "url": u,
                    "title": "【回答】" + (r.get("title") or f"回答_{ans_id}"),
                    "publish_time": _item_publish_time(r, ans_id),
                    "content_html": "",
                    "excerpt": "",
                    "like_count": r.get("votes"),
                    "content_type": "answer"  # 知乎问题回答
                })

            # ==========================================================
            # 步骤 3: 全量抓取博主「想法」Tab（短内容，URL 形如 /pin/{id}，未勾选则跳过）
            # 说明：想法列表卡片正文是折叠的（"…阅读全文"），列表页拿不到
            # 完整内容，因此此处仅收集链接与时间，正文由详情阶段逐篇补全
            # ==========================================================
            pin_items, wall_pins = [], ""
            if "pins" in selected_types:
                try:
                    page.goto(f"https://www.zhihu.com/people/{url_token}/pins", wait_until="domcontentloaded", timeout=25000)
                    time.sleep(2.0)
                except Exception:
                    pass
                pin_items, wall_pins = _scroll_collect("pin")
            if wall_pins:
                # 被登录墙/风控截断：如实告知用户列表不完整，而不是静默导出一部分
                wall_label = "登录墙（知乎要求登录）" if wall_pins == "login" else "安全验证（知乎风控）"
                wall_hint = ("登录态可能已过期或被风控，请退出后重新扫码登录再试" if has_zc0
                             else "建议在设置中同步/扫码知乎 Cookie 后重试") if wall_pins == "login" else "建议稍后重试，或降低抓取频率"
                warnings.append(f"⚠️ 想法列表被知乎{wall_label}截断，只加载到 {len(pin_items)} 条，{wall_hint}")
                if progress_callback:
                    progress_callback(f"⚠️ 想法列表被知乎{wall_label}截断，只加载到 {len(pin_items)} 条...", len(all_articles), 0)
            for r in pin_items:
                u = r.get("url") or ""
                if u in seen_urls:
                    continue
                if max_articles and len(all_articles) >= max_articles:
                    break
                seen_urls.add(u)
                pin_id = u.rstrip("/").split("/")[-1]
                # 想法没有传统标题：列表阶段已从卡片折叠正文提取第一句，
                # 这里清理空白与行尾残留（分隔线「|」、截断符「…」），
                # 超过 40 字截断加省略号（与详情阶段标题规则一致）；
                # 空则回退 ID 占位。详情抓取阶段会用全文首行重新生成标题覆盖
                pin_head = re.sub(r"\s+", " ", (r.get("title") or "")).strip()
                pin_head = re.sub(r"[\s|…]+$", "", pin_head)
                if len(pin_head) > 40:
                    pin_head = pin_head[:40].rstrip() + "…"
                all_articles.append({
                    "id": pin_id or u,
                    "url": u,
                    "title": "【想法】" + (pin_head or f"想法_{pin_id}"),
                    "publish_time": _item_publish_time(r, pin_id),
                    "content_html": "",
                    "excerpt": "",
                    "content_type": "pin"  # 知乎想法（短内容）
                })

            # ==========================================================
            # 步骤 4: 最后访问专栏页，建立「文章 URL -> 专栏名」映射并打标
            # （专栏列表接口不受签名保护，随时可访问；放在最后顺路完成。
            #   未勾选文章类型时整体跳过：专栏映射只会产出文章条目，
            #   对纯回答/想法检索纯属白跑，还会把未勾选的文章混进清单）
            # ==========================================================
            try:
                if "articles" not in selected_types:
                    raise LookupError("未勾选文章类型，跳过专栏映射")
                page.goto(f"https://www.zhihu.com/people/{url_token}/columns", wait_until="domcontentloaded", timeout=25000)
                time.sleep(1.5)
                # 轻微滚动一次，触发可能的懒加载内容
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                time.sleep(0.8)

                # 提取专栏 ID：新版链接为 www.zhihu.com/column/c_xxx，旧版为 zhuanlan.zhihu.com/{slug}
                col_links = page.evaluate('''() => {
                    const out = [];
                    document.querySelectorAll('a[href*="/column/"], a[href*="zhuanlan.zhihu.com"]').forEach(a => {
                        const href = a.href || '';
                        let m = href.match(/zhihu\\.com\\/column\\/([A-Za-z0-9_-]+)\\/?$/);
                        if (!m) m = href.match(/zhuanlan\\.zhihu\\.com\\/([A-Za-z0-9_-]+)\\/?$/);
                        if (m) out.push({ id: m[1], text: (a.innerText || '').trim().slice(0, 60) });
                    });
                    return out;
                }''')

                # 按 ID 去重
                slugs = {}
                for lk in col_links or []:
                    slugs.setdefault(lk.get("id"), lk.get("text") or "")

                if not slugs:
                    # 专栏页可能被登录墙拦截（未配置 Cookie 或 Cookie 失效）
                    wall = page.evaluate("document.body.innerText.includes('请登录后查看')")
                    print(f"[知乎] 未能从专栏页解析到专栏（登录墙: {wall}）。如需专栏分组，请在设置中配置有效知乎 Cookie")

                print(f"[知乎] 从专栏页解析到 {len(slugs)} 个专栏: {list(slugs.keys())}")

                # 滚动采集已结束、进入静默的专栏校对阶段前先上报一次，
                # 否则多专栏博主这一步要磨几分钟，UI 会冻在最后一次滚动消息上，用户必以为卡死
                if progress_callback:
                    progress_callback(
                        f"列表滚动完成，正在校对 {len(slugs)} 个专栏的文章归属（此步较慢，请稍候）...",
                        len(all_articles), 0)

                # 专栏归属映射：key=文章 URL, value=该文章所属的专栏名列表
                # 注意：「文章」是全量集合，专栏只是文章的归类标签（一篇文章可属于多个专栏）
                column_map: Dict[str, List[str]] = {}
                column_times: Dict[str, int] = {}
                for ci, slug in enumerate(list(slugs), 1):
                    if not slug:
                        continue
                    # 获取专栏名称（失败则退回链接文本或 slug）
                    col_title = slugs.get(slug) or slug
                    try:
                        col_meta = page.evaluate(f'''async () => {{
                            try {{
                                const resp = await fetch('/api/v4/columns/{slug}', {{ signal: AbortSignal.timeout(8000) }});
                                if (!resp.ok) return null;
                                return await resp.json();
                            }} catch(e) {{
                                return null;
                            }}
                        }}''')
                        if col_meta and col_meta.get("title"):
                            col_title = col_meta.get("title")
                    except Exception:
                        pass

                    if progress_callback:
                        progress_callback(
                            f"正在校对专栏归属 (第 {ci}/{len(slugs)} 个: {col_title[:20]})...",
                            len(all_articles), 0)

                    # 分页拉取该专栏下的全部文章 URL（/articles 失败时退回 /items）
                    coff = 0
                    while True:
                        col_articles = page.evaluate(f'''async () => {{
                            try {{
                                const resp = await fetch('/api/v4/columns/{slug}/articles?limit=20&offset={coff}', {{ signal: AbortSignal.timeout(8000) }});
                                if (!resp.ok) return null;
                                return await resp.json();
                            }} catch(e) {{
                                return null;
                            }}
                        }}''')
                        if not col_articles:
                            col_articles = page.evaluate(f'''async () => {{
                                try {{
                                    const resp = await fetch('/api/v4/columns/{slug}/items?limit=20&offset={coff}', {{ signal: AbortSignal.timeout(8000) }});
                                    if (!resp.ok) return null;
                                    return await resp.json();
                                }} catch(e) {{
                                    return null;
                                }}
                            }}''')
                        col_items = (col_articles or {}).get("data", [])
                        if not col_items:
                            break
                        for a in col_items:
                            au = a.get("url") or f"https://zhuanlan.zhihu.com/p/{a.get('id')}"
                            norm_url = _norm_article_url(au)
                            column_map.setdefault(norm_url, []).append(col_title)
                            timestamp = _created_timestamp(a)
                            if timestamp:
                                column_times[norm_url] = timestamp
                        col_paging = (col_articles or {}).get("paging", {})
                        if col_paging.get("is_end", True):
                            break
                        coff += 20
                        time.sleep(0.3)  # 轻微延迟，避免触发反爬

                    # 兜底：专栏接口可能漏掉个别文章（实测会少 1 篇），
                    # 再滚动专栏页面本身，从 DOM 里补充文章链接求并集
                    try:
                        page.goto(f"https://www.zhihu.com/column/{slug}", wait_until="domcontentloaded", timeout=25000)
                        time.sleep(1.5)
                        stable_rounds = 0
                        last_count = 0
                        while stable_rounds < 3:
                            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                            time.sleep(0.8)
                            p_links = page.evaluate('''() => {
                                const out = new Set();
                                document.querySelectorAll('a[href*="/p/"]').forEach(a => {
                                    const href = a.href || '';
                                    if (/zhihu\\.com\\/p\\/\\d+/.test(href)) out.add(href);
                                });
                                return Array.from(out);
                            }''') or []
                            if len(p_links) == last_count:
                                stable_rounds += 1
                            else:
                                stable_rounds = 0
                                last_count = len(p_links)
                            if last_count >= 500:  # 防御性上限，避免异常页面死循环
                                break
                        for href in p_links:
                            # 新版专栏页在 www.zhihu.com 域下，/p/ 链接可能是 www 前缀，统一归一化
                            column_map.setdefault(_norm_article_url(href), []).append(col_title)
                        print(f"[知乎] 专栏【{col_title}】页面 DOM 补充后累计映射 {sum(1 for v in column_map.values() if col_title in v)} 篇")
                    except Exception as _col_e:
                        print(f"[知乎] 专栏【{col_title}】页面 DOM 兜底解析失败: {_col_e}")

                # 统一打标：专栏只是文章的归类标签——文章的 content_type 保持
                # 「article」不变，仅把所属专栏名写入 column_title 字段
                marked = 0
                for art in all_articles:
                    col_hits = column_map.get(_norm_article_url(art.get("url") or ""))
                    if col_hits and art.get("content_type") == "article":
                        # 去重后拼接（一篇文章可能同时被收入多个专栏）
                        art["column_title"] = "、".join(dict.fromkeys(col_hits))
                        marked += 1
                    if art.get("content_type") == "article" and not art.get("publish_time"):
                        art["publish_time"] = _format_zhihu_timestamp(column_times.get(_norm_article_url(art.get("url") or "")))
                print(f"[知乎] 专栏映射完成，共为 {marked} 篇文章标注专栏归属")

                # 补全：专栏里存在、但主页「文章」Tab 滚动加载时漏掉的文章，
                # 从专栏映射中挑出来补进列表（缩小与主页标称文章数的差距）
                # 标题先占位，详情抓取阶段会从文章页面取回真实标题覆盖
                added = 0
                norm_seen = {_norm_article_url(s) for s in seen_urls}
                for art_url, cols in column_map.items():
                    if not art_url or art_url in norm_seen:
                        continue
                    art_id = art_url.rstrip("/").split("/")[-1]
                    all_articles.append({
                        "id": art_id or art_url,
                        "url": art_url,
                        "title": "【文章】知乎文章_" + art_id,
                        "publish_time": _format_zhihu_timestamp(column_times.get(art_url)),
                        "content_html": "",
                        "excerpt": "",
                        "content_type": "article",
                        "column_title": "、".join(dict.fromkeys(cols)) if cols else None
                    })
                    seen_urls.add(art_url)
                    norm_seen.add(art_url)
                    added += 1
                if added:
                    print(f"[知乎] 从专栏映射补全 {added} 篇主页文章 Tab 漏掉的文章")
            except Exception as e:
                print(f"枚举知乎专栏异常（不影响文章抓取）: {e}")

            browser.close()
    except Exception as e:
        print(f"Playwright 同步抓取异常: {e}")
        # 引擎级崩溃（杀软误杀无头浏览器、Edge/Chromium 缺失、内存不足等）绝不能
        # 静默归零：必须把异常原样写进警告，否则用户只会看到"没检索到文章"，
        # 排查方向被彻底带偏（2026-10-25 用户已登录仍 0 结果报障的嫌疑根因之一）
        warnings.append(
            f"⚠️ 抓取引擎在本机运行异常：{type(e).__name__}: {e}。"
            "常见原因：杀毒软件（360/电脑管家）拦截了内置无头浏览器、系统缺少 Edge/Chromium，或内存不足。"
            "请将抓取引擎加入杀软白名单后重启软件再试；若反复出现请把本提示截图反馈给开发者。"
        )

    # ==============================================================
    # 完整性校验：把实际抓到的篇数与博主主页声明的总篇数比对，
    # 少于 90% 视为"没抓全"，生成警告透传给前端（避免静默漏抓）
    # ==============================================================
    declared_total = None  # 博主主页声明的总篇数（回答+文章），供前端显示"标称 X 篇"
    try:
        n_articles = sum(1 for a in all_articles if a.get("content_type") == "article")
        n_answers = sum(1 for a in all_articles if a.get("content_type") == "answer")
        n_pins = sum(1 for a in all_articles if a.get("content_type") == "pin")
        # 未勾选的类型不参与完整性比对与标称总数（否则会被误报「未抓全」）
        declared_articles = _parse_count(declared.get("文章", "")) if "articles" in selected_types else 0
        declared_answers = _parse_count(declared.get("回答", "")) if "answers" in selected_types else 0
        declared_pins = _parse_count(declared.get("想法", "")) if "pins" in selected_types else 0
        # 把声明总数上报给前端：检索清单弹窗会显示「标称 X 篇 vs 收录 Y 篇」，
        # 用户一眼就能看出是否抓全（此前这里一直是空，导致漏抓毫无提示）
        if declared_articles + declared_answers + declared_pins > 0:
            declared_total = declared_articles + declared_answers + declared_pins
        # 知乎主页的声明数量是博主本人视角（含“仅自己可见”的私密内容），访客视角通常只能看到公开内容。
        # 差异在 25% 以内多数情况下属于正常（博主删除、设为私密、平台下架等），不必动不动就报警。
        completeness_threshold = 0.75
        has_login_cookie = bool(cookies and "z_c0" in cookies)

        if declared_articles > 0 and n_articles < declared_articles * completeness_threshold:
            reason_hint = (
                "当前未检测到有效登录 Cookie (z_c0)，知乎很可能只返回了游客可见部分。"
                if not has_login_cookie else
                "可能受知乎登录墙/风控影响，或差额内容已被博主设为私密/仅自己可见。"
            )
            warnings.append(
                f"⚠️ 文章未抓全：主页声明约 {declared_articles} 篇，本次仅加载到 {n_articles} 篇。{reason_hint}"
                f"建议在工作台「设置」中通过浏览器扩展同步、扫码登录或手动粘贴 Cookie 后重试。"
            )
        if declared_answers > 0 and n_answers < declared_answers * completeness_threshold:
            reason_hint = (
                "当前未检测到有效登录 Cookie (z_c0)，知乎很可能只返回了游客可见部分。"
                if not has_login_cookie else
                "可能受知乎登录墙/风控影响，或差额内容已被博主设为私密/仅自己可见。"
            )
            warnings.append(
                f"⚠️ 回答未抓全：主页声明约 {declared_answers} 篇回答，本次仅加载到 {n_answers} 篇。{reason_hint}"
                f"建议在工作台「设置」中通过浏览器扩展同步、扫码登录或手动粘贴 Cookie 后重试。"
            )
        if declared_pins > 0 and n_pins < declared_pins * completeness_threshold:
            reason_hint = (
                "当前未检测到有效登录 Cookie (z_c0)，知乎很可能只返回了游客可见部分。"
                if not has_login_cookie else
                "可能受知乎登录墙/风控影响，或差额内容已被博主设为私密/仅自己可见。"
            )
            warnings.append(
                f"⚠️ 想法未抓全：主页声明约 {declared_pins} 条想法，本次仅加载到 {n_pins} 条。{reason_hint}"
                f"建议在工作台「设置」中通过浏览器扩展同步、扫码登录或手动粘贴 Cookie 后重试。"
            )
        if warnings:
            print(f"[知乎] 完整性警告: {warnings}")
    except Exception as _cmp_e:
        print(f"[知乎] 完整性比对异常（不影响抓取结果）: {_cmp_e}")

    # 如果仍未抓到任何列表内容，返回单篇内容兜底
    if not all_articles and is_direct_article:
        # 根据回退链接判断是专栏文章还是回答
        fallback_type = "answer" if re.search(r"zhihu\.com/question/\d+/answer/\d+", target_fallback_url) else "article"
        all_articles.append({
            "id": target_fallback_url,
            "url": target_fallback_url,
            "title": f"知乎博主文章",
            "publish_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "content_type": fallback_type
        })

    return all_articles, warnings, declared_total

class ZhihuScraper(BaseScraper):
    """知乎全维度博主内容抓取器 (支持专栏/个人主页/单篇内容溯源全量抓取)"""
    
    def __init__(self, target: str, enable_noise_filter: bool = True, max_articles: Optional[int] = None, remove_image_watermark: bool = True, content_types: Optional[List[str]] = None):
        super().__init__(target, enable_noise_filter=enable_noise_filter, max_articles=max_articles, remove_image_watermark=remove_image_watermark)
        self.cookies = get_saved_zhihu_cookies()
        self.author_info_cache = {}
        # 内容类型勾选（前端检索前可选 文章/回答/想法）；非法值与空集一律回退全量，
        # 兼容不传该参数的旧版前端
        valid_types = {"articles", "answers", "pins"}
        selected = {t for t in (content_types or []) if t in valid_types}
        self.content_types = selected if selected else valid_types
        # ===== 详情抓取的浏览器复用（性能优化）=====
        # 旧实现每篇文章都冷启动一个完整 Chromium（约 2~3 秒/篇），几百篇的任务白白浪费十几分钟。
        # 新实现：首次抓取时在专用单线程内创建一次浏览器，之后逐篇复用同一个 page；
        # Playwright sync API 对象必须固定在创建它的线程里使用，因此用 max_workers=1
        # 的线程池保证所有详情抓取都跑在同一个线程上（任务本身也是串行 await，无并发冲突）。
        self._detail_pool = None    # 惰性创建的单线程执行器
        self._shared = None         # {"pw", "browser", "page"}，仅能在该执行器线程内访问

    def _is_direct_article_url(self) -> bool:
        return bool(re.search(r"zhuanlan\.zhihu\.com/p/\d+|zhihu\.com/question/\d+/answer/\d+|zhihu\.com/p/\d+", self.target))

    def _is_column_url(self) -> bool:
        return bool(re.search(r"zhuanlan\.zhihu\.com/(?:c_|column/)|zhihu\.com/column/", self.target))

    def _is_people_url(self) -> bool:
        return bool(re.search(r"zhihu\.com/people/([a-zA-Z0-9\-_]+)", self.target))

    def _extract_id(self) -> str:
        match = re.search(r"(?:zhuanlan\.zhihu\.com/(?:c_|column/)|zhihu\.com/column/)([a-zA-Z0-9\-_]+)", self.target)
        if match:
            return match.group(1)
        match = re.search(r"zhihu\.com/people/([a-zA-Z0-9\-_]+)", self.target)
        if match:
            return match.group(1)
        match = re.search(r"(?:zhuanlan\.zhihu\.com/p/|zhihu\.com/p/)(\d+)", self.target)
        if match:
            return match.group(1)
        match = re.search(r"zhihu\.com/question/\d+/answer/(\d+)", self.target)
        if match:
            return match.group(1)
            
        return self.target.strip("/ ")

    async def _resolve_author_from_single_content(self, url: str) -> Optional[Dict[str, str]]:
        """从单篇知乎文章或回答中，逆向溯源提取文章作者的 url_token 和昵称（线程隔离，防 Windows 异步冲突）"""
        return await asyncio.to_thread(_resolve_author_sync, url, self.cookies)

    # ==============================================================
    # 详情抓取：复用浏览器的实现（性能优化核心）
    # 旧实现每篇都 `sync_playwright()` 冷启动完整 Chromium 再销毁（约 2~3 秒/篇），
    # 几百篇的任务累计浪费十几分钟。新实现只在首篇创建一次浏览器，
    # 之后每篇仅复用同一个 page 做 goto + 提取（防风控的 1.5 秒等待保留不变）。
    # ==============================================================

    def _scrape_detail_shared(self, url: str) -> Dict[str, str]:
        """在专用单线程内用复用的浏览器页面抓取单篇正文与标题。
        首次调用时惰性创建浏览器；本方法只允许在 _detail_pool 线程内执行。"""
        import time
        from playwright.sync_api import sync_playwright

        res = {"title": "", "html": ""}
        try:
            # 首篇：创建一次浏览器运行时并注入登录态（后续所有篇目直接复用）
            if self._shared is None:
                pw = sync_playwright().start()
                try:
                    browser = pw.chromium.launch(channel="msedge", headless=True, args=['--disable-blink-features=AutomationControlled'])
                except Exception:
                    browser = pw.chromium.launch(headless=True, args=['--disable-blink-features=AutomationControlled'])

                context = browser.new_context(
                    user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0'
                )
                if self.cookies:
                    cookie_objs = [{"name": k, "value": v, "domain": ".zhihu.com", "path": "/"} for k, v in self.cookies.items()]
                    context.add_cookies(cookie_objs)
                else:
                    context.add_cookies([
                        {"name": "d_c0", "value": "AGCYyO_uBxqPTv1-XpL4_4h3f8s9a0b1c2d=", "domain": ".zhihu.com", "path": "/"}
                    ])
                self._shared = {"pw": pw, "browser": browser, "page": context.new_page()}

            page = self._shared["page"]
            page.goto(url, wait_until="domcontentloaded", timeout=20000)
            time.sleep(1.5)  # 防风控拟人化等待，保持与旧版一致不压缩

            extracted = page.evaluate('''() => {
                // 想法详情页 (/pin/{id}) 没有 h1 标题，需用页面 <title> 兜底，
                // 其格式为「作者名 的想法: 正文前缀 - 知乎」
                const isPin = /zhihu\\.com\\/pin\\/\\d+/.test(location.href);
                const titleEl = document.querySelector('h1.Post-Title, .QuestionHeader-title, h1');
                let title = titleEl ? titleEl.innerText.trim() : '';
                if (!title && isPin) {
                    title = (document.title || '').replace(/\\s*-\\s*知乎\\s*$/, '').trim();
                }
                // 想法正文必须精确命中 .RichContent-inner 内的正文本体（.RichText）：
                // 若直接用外层 .css-79elbk 会把整个评论区都抓进来
                const pinSel = '.RichContent-inner .RichText, .Post-RichText, .RichContent-inner, .RichText';
                const normSel = '.Post-RichText, .RichContent-inner, .RichText, .css-79elbk';
                const richEl = document.querySelector(isPin ? pinSel : normSel);
                return {
                    title: title,
                    html: richEl ? richEl.innerHTML : ''
                };
            }''')

            if extracted:
                res["title"] = extracted.get("title", "")
                res["html"] = extracted.get("html", "")
        except Exception as e:
            print(f"详情抓取异常（浏览器复用模式）: {e}")

        return res

    async def _scrape_detail_async(self, url: str) -> Dict[str, str]:
        """把详情抓取提交到专用单线程执行器（保证 Playwright 对象始终在同一线程使用）"""
        from concurrent.futures import ThreadPoolExecutor
        if self._detail_pool is None:
            self._detail_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="zhihu-detail")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._detail_pool, self._scrape_detail_shared, url)

    async def close(self):
        """任务结束清理：先在专用线程内关闭复用的浏览器，再关闭 HTTP 客户端"""
        if self._detail_pool is not None:
            pool, shared = self._detail_pool, self._shared
            self._detail_pool, self._shared = None, None

            def _cleanup_browser():
                try:
                    if shared:
                        shared["browser"].close()
                        shared["pw"].stop()
                except Exception as e:
                    print(f"知乎复用浏览器清理异常: {e}")

            try:
                pool.submit(_cleanup_browser).result(timeout=15)
            except Exception:
                pass
            pool.shutdown(wait=False)
        await super().close()

    async def get_author_info(self) -> Dict[str, Any]:
        """获取目标博主或专栏的元数据信息"""
        if self.author_info_cache:
            return self.author_info_cache

        # 1. 如果是专栏
        if self._is_column_url():
            col_id = self._extract_id()
            author_name = f"知乎专栏_{col_id}"
            try:
                api_url = f"https://www.zhihu.com/api/v4/columns/{col_id}"
                resp = await self.client.get(api_url, headers=DEFAULT_HEADERS, cookies=self.cookies)
                if resp.status_code == 200:
                    data = resp.json()
                    author_name = data.get("title") or (data.get("author", {}).get("name", col_id))
            except Exception:
                pass
            res = {"name": author_name, "target_id": col_id, "platform": "知乎"}
            self.author_info_cache = res
            return res

        # 2. 如果是单篇或单回答链接，自动逆向溯源博主
        if self._is_direct_article_url():
            author_data = await self._resolve_author_from_single_content(self.target)
            if author_data:
                res = {
                    "name": author_data.get("name", author_data["url_token"]),
                    "target_id": author_data["url_token"],
                    "platform": "知乎",
                    "sourced_from_article": True
                }
                self.author_info_cache = res
                return res

        # 3. 如果是个人主页或 url_token
        target_id = self._extract_id()
        author_name = target_id
        try:
            api_url = f"https://www.zhihu.com/api/v4/members/{target_id}"
            resp = await self.client.get(api_url, headers=DEFAULT_HEADERS, cookies=self.cookies)
            if resp.status_code == 200:
                data = resp.json()
                author_name = data.get("name", target_id)
        except Exception:
            pass

        res = {"name": author_name, "target_id": target_id, "platform": "知乎"}
        self.author_info_cache = res
        return res

    async def get_article_list(self, progress_callback: Optional[Callable[[str, int, int], None]] = None) -> List[Dict[str, str]]:
        """全量获取博主所有历史回答与专栏文章"""
        
        # 1. 如果用户明确指定了仅抓取专栏
        if self._is_column_url():
            return await self._get_column_articles(progress_callback)

        # 2. 确定博主 url_token
        author_info = await self.get_author_info()
        url_token = author_info.get("target_id", self._extract_id())
        author_name = author_info.get("name", url_token)

        # 单篇回答/文章链接溯源作者失败时，url_token 会退化成回答 ID（无效主页），
        # 后续抓取必然 0 结果。必须提前亮明，否则用户看到的是莫名其妙的"没有文章"
        if self._is_direct_article_url() and not author_info.get("sourced_from_article"):
            self.explanation = (
                f"⚠️ 无法从该回答/文章链接溯源出博主主页（可能被杀毒软件拦截无头浏览器，或页面加载失败），"
                f"退回目标 ID「{url_token}」抓取必然为空。请直接粘贴博主主页链接重试；"
                f"若反复出现请把抓取引擎加入杀软白名单后重启软件。"
            )

        if progress_callback:
            _labels = {"articles": "文章", "answers": "回答", "pins": "想法"}
            scope = "、".join(_labels[t] for t in ("articles", "answers", "pins") if t in self.content_types)
            progress_callback(f"已锁定博主【{author_name}】(@{url_token})，本次仅检索：{scope}...", 0, 0)

        # 3. 通过工作线程中的同步 Playwright 自动化获取博主全部回答和文章
        articles, warnings, declared_total = await asyncio.to_thread(
            _scrape_user_all_content_sync,
            url_token,
            author_name,
            self.cookies,
            self.max_articles,
            self.target,
            self._is_direct_article_url(),
            progress_callback,
            self.content_types
        )
        # 完整性警告（列表可能没抓全）写入 explanation，
        # task_manager 会自动透传到前端任务详情中展示；
        # 若此前已写入溯源失败等前置说明，合并而非覆盖
        if warnings:
            self.explanation = "\n".join(filter(None, [self.explanation, "\n".join(warnings)]))
            if any("未抓全" in w for w in warnings):
                self.list_truncated = True
        # 声明总数（回答+文章）上报：前端检索清单弹窗会显示「标称 X 篇 vs 收录 Y 篇」
        if declared_total:
            self.declared_count = declared_total
        return articles

    async def _get_column_articles(self, progress_callback: Optional[Callable[[str, int, int], None]] = None) -> List[Dict[str, str]]:
        """抓取专栏文章列表"""
        target_id = self._extract_id()
        articles = []
        offset = 0
        limit = 20

        while True:
            api_url = f"https://www.zhihu.com/api/v4/columns/{target_id}/items?limit={limit}&offset={offset}"
            try:
                resp = await self.client.get(api_url, headers=DEFAULT_HEADERS, cookies=self.cookies)
                if resp.status_code != 200:
                    break
                data = resp.json()
                items = data.get("data", [])
                if not items:
                    break
                    
                for item in items:
                    article_id = str(item.get("id", ""))
                    title = item.get("title", "")
                    url = item.get("url", "") or f"https://zhuanlan.zhihu.com/p/{article_id}"
                            
                    publish_time = _format_zhihu_timestamp(_created_timestamp(item))
                            
                    articles.append({
                        "id": article_id or url,
                        "url": url,
                        "title": "【专栏文章】" + (title or f"知乎文章_{article_id}"),
                        "publish_time": publish_time,
                        "content_html": item.get("content", ""),
                        "excerpt": item.get("excerpt", ""),
                        "content_type": "column_article",  # 专栏文章
                        "column_title": column_meta.get("title") if column_meta else None
                    })
                    
                    if self.max_articles and len(articles) >= self.max_articles:
                        return articles
                        
                if progress_callback:
                    progress_callback(f"已发现知乎专栏文章 {len(articles)} 篇...", len(articles), 0)
                    
                paging = data.get("paging", {})
                if paging.get("is_end", True):
                    break
                offset += limit
                if offset > 2000:
                    break
            except Exception:
                break
                
        return articles

    async def scrape_article_detail(self, article_meta: Dict[str, str]) -> ArticleItem:
        """获取文章/回答的完整清洗正文"""
        url = article_meta["url"]
        title = article_meta.get("title", "知乎文章")
        publish_time = article_meta.get("publish_time", "")
        author_info = await self.get_author_info()
        author = author_info.get("name", "知乎博主")
        raw_html = article_meta.get("content_html", "")
        # 继承列表阶段已识别的内容类型（专栏文章/普通知乎文章/回答）
        content_type = article_meta.get("content_type") or ("answer" if re.search(r"zhihu\.com/question/\d+/answer/\d+", url) else "article")
        column_title = article_meta.get("column_title")

        # 如果列表未直接提供正文，使用复用浏览器抓取详情（避免逐篇冷启动 Chromium）
        if not raw_html or len(raw_html.strip()) < 10:
            extracted = await self._scrape_detail_async(url)
            if extracted.get("title"):
                title = extracted["title"]
            if extracted.get("html"):
                raw_html = extracted["html"]

        # 想法没有标题：把详情页兜底标题「作者名 的想法: 正文前缀」里的正文
        # 前缀剥出来，再用正文首行生成可读标题（策略与微博纯博文一致，截 40 字）
        if content_type == "pin":
            pin_heading = title
            m = re.search(r"的想法[:：]\s*(.*)$", pin_heading or "", re.S)
            if m:
                pin_heading = m.group(1).strip()
            first_line = ""
            if raw_html:
                # 去掉 HTML 标签后取第一段非空文本作为标题
                text_only = re.sub(r"<[^>]+>", "\n", raw_html)
                for line in text_only.splitlines():
                    line = line.strip()
                    if line:
                        first_line = line
                        break
            pin_id_m = re.search(r"/pin/(\d+)", url)
            title = first_line or pin_heading or (f"想法_{pin_id_m.group(1)}" if pin_id_m else "知乎想法")
            # 清理行尾残留：知乎想法正文的视觉分隔线会导出为文本「|」，
            # 截断符「…」也不是作者原文，一并去掉（仅去行尾，不动正文中间）
            title = re.sub(r"[\s|…]+$", "", title)
            # 首行若只有分隔符（清完为空），回退到兜底标题
            if not title:
                title = pin_heading or (f"想法_{pin_id_m.group(1)}" if pin_id_m else "知乎想法")
            if len(title) > 40:
                title = title[:40].rstrip() + "…"

        if raw_html:
            cleaned_html, md_content, images = clean_html_content(raw_html, self.enable_noise_filter, remove_watermark=self.remove_image_watermark)
            return ArticleItem(
                id=url,
                title=title,
                author=author,
                publish_time=publish_time,
                url=url,
                platform="知乎",
                summary=article_meta.get("excerpt", ""),
                content_html=cleaned_html,
                content_markdown=md_content,
                images=images,
                like_count=article_meta.get("like_count"),
                content_type=content_type,
                column_title=column_title
            )

        return ArticleItem(
            id=url,
            title=title,
            author=author,
            publish_time=publish_time,
            url=url,
            platform="知乎",
            content_html="<p>内容提取失败或需要登录知乎账号</p>",
            content_markdown="内容提取失败或需要登录知乎账号",
            images=[],
            like_count=article_meta.get("like_count"),
            content_type=content_type,
            column_title=column_title
        )
