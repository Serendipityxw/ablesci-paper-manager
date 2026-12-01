# -*- coding: utf-8 -*-
"""
科研通 (AbleSci) 多账号论文求助与 PDF 下载管理系统
==================================================
启动:
    pip install -r requirements.txt
    playwright install chromium
    python app.py                      # 或: uvicorn app:app --host 127.0.0.1 --port 8000
然后浏览器打开 http://127.0.0.1:8000

首次使用:
    1. 添加账号 -> 微信扫码登录(有界面浏览器; 登录态保存在 profiles/<账号名>/, Cookie 有效期以网站为准)
    2. 点开登记请求 -> 填论文题目/链接 -> 任务入队
    3. 用"调试快照"核对页面选择器, 确认无误后点"启动/继续队列"(默认暂停)
    4. 队列运行期间: 每条任务提交前自动检测积分(低于 MIN_POINTS 则标记"积分不足"并跳过),
       提交后刷新剩余积分; 后台定时轮询消息页, 有答复自动下载 PDF 到 downloads/

首测调参: 页面地址与 DOM 选择器全部集中在下方 SELECTORS 字典,
与实际网页不符时直接修改这里并重启后端即可; 各账号的"调试快照"按钮会
把页面 HTML/截图存到 debug/ 目录并输出候选选择器命中数, 用于快速定位。
"""
import asyncio
import json
import os
import re
import shutil
import tempfile
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import urljoin, urlparse

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import async_playwright
from pydantic import BaseModel

# ---------------------------------------------------------------- 路径与目录
BASE_DIR = Path(__file__).resolve().parent
PROFILES_DIR = BASE_DIR / "profiles"      # 每个账号独立的浏览器配置目录(登录态)
DOWNLOADS_DIR = BASE_DIR / "downloads"    # 下载的论文 PDF
DEBUG_DIR = BASE_DIR / "debug"            # 首测时保存的页面 HTML/截图
STATIC_DIR = BASE_DIR / "static"
STATE_FILE = BASE_DIR / "state.json"

for _d in (PROFILES_DIR, DOWNLOADS_DIR, DEBUG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- 可调配置
CONFIG_DEFAULTS = {
    "MIN_POINTS": 10,             # 发单前最低积分阈值, 低于此值任务标记"积分不足"
    "SUBMIT_HEADLESS": False,     # False=提交任务时有界面浏览器(首测建议观察); True=无头静默
    "SUBMIT_SUCCESS_WAIT_SEC": 45,  # 点击提交后等待成功标志的最长秒数
    "LOGIN_TIMEOUT_SEC": 300,     # 微信扫码最长等待秒数
    "POINTS_WAIT_SEC": 20,        # 积分元素最长等待/重试秒数
    "POLL_INTERVAL_SEC": 60,      # 队列运行期间答复轮询间隔秒数
}

# ---------------------------------------------------------------- 页面选择器(首测按实际 DOM 修改此处)
# 默认候选选择器。页面 DOM 可能变化，首测时使用“选择器快照”核对后再调整。
SELECTORS = {
    "urls": {
        "login_check": "https://www.ablesci.com/my/message",  # 登录态检测页; 未登录会跳 /site/login
        "points_pages": [                                     # 依次尝试提取积分的页面
            "https://www.ablesci.com/my/message",
            "https://www.ablesci.com/my/point",
        ],
        "submit_form": "https://www.ablesci.com/assist/create",  # 发布文献求助页
        "home": "https://www.ablesci.com/",
        "signin_history": "https://www.ablesci.com/my/point",
    },
    # 登录态标识(已登录/未登录)
    "logged_in_marker": ".able-head-user-confirmed, .top-right-menu-wrapper .user-avatar",
    "signin_button": (
        ".fly-signin-btn, .able-signin-btn, .signin-btn, #day-sign, #signin,"
        " button:has-text('立即签到'), a:has-text('立即签到'),"
        " button:has-text('今日签到'), a:has-text('今日签到'),"
        " button:has-text('签到'), a:has-text('签到')"
    ),
    "signin_history_rows": "table tbody tr",
    "signin_feedback": ".layui-layer",
    "nickname": ".top-right-menu-wrapper [class*=username]",
    "logged_out_marker": ".able-head-user-guest",
    # 登录页"微信扫码登录"按钮
    "wechat_login_btn": ".wx-scan-login-btn",
    # 积分元素候选(逗号分隔, 依次尝试)
    "points_text": (
        "div:has-text('您当前的总积分为') > span.text-bold.text-danger, "
        "#user-point-now, .able-user-points, .user-points, .points-num, .credit-num, .integral-num"
    ),
    "points_regex_near": r"积分\s*[:：]?\s*([\d,\.]+)",  # 优先取"积分"字样附近的数字
    "points_regex_generic": r"\d[\d,\.]*",               # 兜底: 元素内第一个数字
    # 求助表单(发布文献求助页, 首测按实际页面调整)
    "form_title_input": (
        "input[name*='title'], textarea[name*='title'], input[placeholder*='标题'],"
        " input[placeholder*='题目'], input[placeholder*='题名'], #title"
    ),
    "form_link_input": (
        "input[name*='link'], input[name*='url'], input[name*='doi'],"
        " input[placeholder*='链接'], input[placeholder*='DOI'], input[placeholder*='地址'], #link"
    ),
    "form_submit_btn": (
        ".able-auth-submit, button[type='submit'], .layui-btn:has-text('发布'),"
        " .layui-btn:has-text('提交'), button:has-text('发布求助')"
    ),
    "request_status": ".assist-list-index > .fly-panel > .assist-badge",
    "submit_feedback": ".layui-layer",
    "submit_success_marker": (
        ".layui-layer-dialog:has-text('成功'), .layui-layer-msg, .layui-layer-dialog:has-text('发布成功')"
    ),
    # 消息页(答复与 PDF 下载)
    "message_item": "ul.mine-view li, .msg-list li, .message-list li, .layui-timeline-item, table tr",
    "message_link": "a[href*='/assist/detail'], a[href*='/my/']",   # 消息条目内指向求助详情的链接
    "download_status": "#download-status",
    "download_percent": "#download-percent",
    "download_page_marker": "#download-manual-download",
    "site_confirm_button": ".layui-layer-btn0",
    "accept_file_button": ".btn-handle-file[data-type=accept]",
    "pdf_link": "a[href*='.pdf'], a[href*='download']",              # 直链下载
    "pdf_link_text": "a:has-text('下载文件'), a:has-text('下载'), a:has-text('PDF'), a:has-text('附件')",
}

# ---------------------------------------------------------------- 状态持久化


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _default_state() -> dict:
    return {
        "config": dict(CONFIG_DEFAULTS),
        "queue": {"paused": True, "running": False},   # 默认暂停
        "accounts": {},   # name -> {name,status,points,points_checked_at,points_raw,busy,...}
        "tasks": [],
        "downloads": [],
        "next_task_id": 1,
        "log": [],
        "batch_check_running": False,
    }


STATE = _default_state()


def load_state():
    global STATE
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            data["config"] = {**CONFIG_DEFAULTS, **data.get("config", {})}
            data.setdefault("queue", {"paused": True, "running": False})
            data.setdefault("accounts", {})
            data.setdefault("tasks", [])
            data.setdefault("downloads", [])
            data.setdefault("next_task_id", 1)
            data.setdefault("log", [])
            data.setdefault("batch_check_running", False)
            # 重启后清掉上次遗留的忙碌/登录中状态
            data["queue"]["running"] = False
            data["queue"]["paused"] = True
            if "signin_batch" in data:
                data["signin_batch"]["running"] = False
            for acc in data["accounts"].values():
                acc["busy"] = False
                if acc.get("status") == "login_pending":
                    acc["status"] = "not_logged_in"
                acc["login_since"] = None
                acc["cancel_login"] = False
            for t in data["tasks"]:
                t["busy"] = False
                if t.get("status") == "submitting":
                    t["status"] = "failed"
                    t["note"] = "服务重启时提交结果未知；请先核对网站记录，确认未提交后再重新入队。"
                if t.get("status") == "downloaded" and t.get("pdf_path"):
                    if not any(item.get("task_id") == t.get("id") for item in data["downloads"]):
                        stored_path = Path(t["pdf_path"])
                        data["downloads"].append(
                            {
                                "task_id": t.get("id"),
                                "account": t.get("account", ""),
                                "title": t.get("title", ""),
                                "path": str(stored_path),
                                "filename": stored_path.name,
                                "downloaded_at": t.get("updated_at", _now()),
                                "note": t.get("note", ""),
                            }
                        )
            STATE = data
            save_state()
        except Exception as e:
            raise RuntimeError(
                f"state.json 读取失败，原文件已保留；请修复后再启动: {e}"
            ) from e
    else:
        log("未找到 state.json, 已创建全新状态(队列默认暂停)")


def save_state():
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=STATE_FILE.parent,
                prefix=".state-",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = temp_file.name
                json.dump(STATE, temp_file, ensure_ascii=False, indent=2)
                temp_file.write("\n")
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, STATE_FILE)
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
    except Exception as e:
        print(f"[state] 保存失败: {e}")


def log(msg: str):
    line = f"[{_now()}] {msg}"
    print(line, flush=True)
    STATE["log"].append(line)
    STATE["log"] = STATE["log"][-400:]
    save_state()


def get_account(name: str):
    return STATE["accounts"].get(name)


def upsert_account(name: str) -> dict:
    if name not in STATE["accounts"]:
        STATE["accounts"][name] = {
            "name": name,
            "status": "not_logged_in",   # not_logged_in / login_pending / logged_in / session_expired
            "points": None,
            "points_checked_at": None,
            "points_raw": None,
            "busy": False,
            "login_since": None,
            "cancel_login": False,
        }
    return STATE["accounts"][name]


def _account_profile_path(name: str) -> Path:
    """Return a profile path contained under profiles/."""
    profile_root = PROFILES_DIR.resolve()
    profile_name = (get_account(name) or {}).get("profile_name", name)
    profile = (profile_root / profile_name).resolve()
    if profile.parent != profile_root:
        raise ValueError("账号名不能包含路径分隔或目录跳转。")
    return profile


def _record_download(task: dict, path: str, note: str) -> None:
    STATE.setdefault("downloads", []).append(
        {
            "task_id": task["id"],
            "account": task["account"],
            "title": task["title"],
            "path": str(Path(path).resolve()),
            "filename": Path(path).name,
            "downloaded_at": _now(),
            "note": note,
        }
    )
    save_state()


def find_task(tid: int):
    for t in STATE["tasks"]:
        if t["id"] == tid:
            return t
    return None


def _set_task(task: dict, status: str, note: str = ""):
    task["status"] = status
    if note:
        task["note"] = note
    task["updated_at"] = _now()
    save_state()


def _safe(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(s)).strip("._ ") or "file"


def _pdf_name(task: dict) -> str:
    return f"{task['id']:03d}_{_safe(task['title'][:60])}.pdf"


# ---------------------------------------------------------------- Playwright 基础设施
_pw = None
_account_locks: dict = {}
_signin_batch_task = None


def account_lock(name: str) -> asyncio.Lock:
    if name not in _account_locks:
        _account_locks[name] = asyncio.Lock()
    return _account_locks[name]


async def launch_account_context(name: str, headless: bool):
    """为账号打开独立持久化浏览器(登录态存在 profiles/<账号名>/)。"""
    global _pw
    if _pw is None:
        _pw = await async_playwright().start()
    profile = _account_profile_path(name)
    profile.mkdir(parents=True, exist_ok=True)
    last_err = None
    for attempt in range(2):
        try:
            ctx = await _pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                headless=headless,
                accept_downloads=True,
                viewport={"width": 1440, "height": 900},
                locale="zh-CN",
            )
            return ctx
        except Exception as e:
            last_err = e
            log(f"[{name}] 浏览器启动失败(第{attempt + 1}次): {e}")
            await asyncio.sleep(3)
    raise RuntimeError(f"无法启动浏览器: {last_err}")


def _cands(sel: str):
    return [s.strip() for s in sel.split(",") if s.strip()]


async def first_visible(page, sel: str):
    """按候选顺序返回页面上第一个存在的定位器, 都没有则 None。"""
    for s in _cands(sel):
        try:
            loc = page.locator(s)
            count = await loc.count()
            for index in range(min(count, 20)):
                candidate = loc.nth(index)
                if await candidate.is_visible():
                    return candidate
        except Exception:
            continue
    return None


async def sync_nickname(name, page):
    account = get_account(name)
    if not account:
        return
    locator = await first_visible(page, SELECTORS["nickname"])
    if locator is not None:
        nickname = (await locator.inner_text()).strip()
        if nickname:
            account["nickname"] = nickname
            account["nickname_synced_at"] = _now()
            save_state()


async def is_logged_in(page) -> bool:
    try:
        loc = page.locator(SELECTORS["logged_in_marker"])
        count = await loc.count()
        for index in range(min(count, 10)):
            if await loc.nth(index).is_visible():
                return True
        return False
    except Exception:
        return False


async def any_page_logged_in(ctx) -> bool:
    for p in ctx.pages:
        try:
            if not p.is_closed() and await is_logged_in(p):
                return True
        except Exception:
            continue
    return False


async def save_snapshot(name: str, tag: str, page):
    """把当前页面 HTML 与截图存到 debug/, 返回两个文件路径。"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = DEBUG_DIR / f"{name}_{tag}_{ts}"
    html_path = base.with_suffix(".html")
    png_path = base.with_suffix(".png")
    try:
        html_path.write_text(await page.content(), encoding="utf-8")
    except Exception as e:
        log(f"[{name}] 保存 HTML 失败: {e}")
    try:
        await page.screenshot(path=str(png_path), full_page=True)
    except Exception as e:
        log(f"[{name}] 保存截图失败: {e}")
    return str(html_path), str(png_path)


# ---------------------------------------------------------------- 积分检测
async def extract_points(page, wait_sec: float = None):
    """等待并提取积分数字。逐个候选选择器尝试, 返回 (数值或None, 原始文本或None)。"""
    wait = wait_sec if wait_sec is not None else STATE["config"].get("POINTS_WAIT_SEC", 20)
    deadline = time.time() + wait
    last_raw = None
    while time.time() < deadline:
        for sel in _cands(SELECTORS["points_text"]):
            try:
                loc = page.locator(sel)
                count = await loc.count()
            except Exception:
                continue
            for index in range(min(count, 5)):
                candidate = loc.nth(index)
                try:
                    if not await candidate.is_visible():
                        continue
                    raw = (await candidate.inner_text()).strip()
                except Exception:
                    continue
                if not raw:
                    continue
                last_raw = raw
                m = re.search(SELECTORS["points_regex_near"], raw)
                num_str = m.group(1) if m else None
                if num_str is None:
                    m = re.fullmatch(SELECTORS["points_regex_generic"], raw)
                    num_str = m.group(0) if m else None
                if num_str:
                    try:
                        num = float(num_str.replace(",", ""))
                        value = int(num) if num == int(num) else num
                        return value, raw
                    except ValueError:
                        pass
        await page.wait_for_timeout(1500)
    return None, last_raw


async def check_points_core(name: str):
    """
    无头打开登录态检测页, 刷新登录状态并提取积分, 更新账号状态。
    返回 (status, points)。调用方必须已持有该账号锁。
    """
    acc = upsert_account(name)
    acc["busy"] = True
    save_state()
    ctx = None
    try:
        ctx = await launch_account_context(name, headless=True)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(SELECTORS["urls"]["login_check"], wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(2500)
        if not await is_logged_in(page):
            acc["status"] = "session_expired" if acc.get("points_checked_at") else "not_logged_in"
            acc["points"] = None
            acc["points_raw"] = None
            acc["points_checked_at"] = _now()
            log(f"[{name}] 检测到未登录, 状态={acc['status']}")
            return acc["status"], None
        points, raw = await extract_points(page)
        if points is None:
            for url in SELECTORS["urls"].get("points_pages", [])[1:]:
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    await page.wait_for_timeout(1500)
                    points, raw = await extract_points(page, wait_sec=10)
                    if points is not None:
                        break
                except Exception as e:
                    log(f"[{name}] 打开积分备用页失败 {url}: {e}")
        await sync_nickname(name, page)
        acc["status"] = "logged_in"
        acc["points"] = points
        acc["points_raw"] = raw
        acc["points_checked_at"] = _now()
        if points is None:
            await save_snapshot(name, "points_fail", page)
            log(f"[{name}] 已登录但积分提取失败(raw={raw!r}), 快照已存 debug/, 请核对 SELECTORS['points_text']")
        else:
            log(f"[{name}] 积分={points} (原始文本: {raw!r})")
        return "logged_in", points
    except Exception as e:
        log(f"[{name}] 积分检测异常: {traceback.format_exc(limit=3)}")
        return acc.get("status", "not_logged_in"), acc.get("points")
    finally:
        if ctx:
            try:
                await ctx.close()
            except Exception:
                pass
        acc["busy"] = False
        save_state()


# ---------------------------------------------------------------- 签到
async def signin_history_today(page):
    """打开积分/签到历史页, 返回今日签到记录文本; 没有记录返回 None。"""
    await page.goto(SELECTORS["urls"]["signin_history"], wait_until="domcontentloaded", timeout=45000)
    if not await is_logged_in(page):
        raise RuntimeError("登录失效，请先重新扫码")
    try:
        await page.locator(SELECTORS["signin_history_rows"]).first.wait_for(timeout=8000)
    except Exception:
        return None   # 表格为空或未加载出行 -> 视为今日无签到记录
    today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    for row in await page.locator(SELECTORS["signin_history_rows"]).all():
        text = (await row.inner_text()).strip()
        if today in text and re.search(r"(?<!连续)签到", text):
            return text
    return None


async def signin_account(name):
    account = get_account(name)
    if not account:
        return {"account": name, "status": "failed", "message": "账号不存在"}
    lock = account_lock(name)
    if account.get("busy") or lock.locked():
        return {"account": name, "status": "skipped", "message": "账号正在执行其他操作，已跳过"}
    async with lock:
        account["busy"] = True
        account["signin_status"] = "running"
        account["signin_message"] = "正在核对今日签到记录"
        save_state()
        ctx = None
        page = None
        result = {"account": name, "status": "failed", "message": "签到未完成"}
        try:
            try:
                ctx = await launch_account_context(name, headless=True)
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(SELECTORS["urls"]["home"], wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(1500)
                if not await is_logged_in(page):
                    account["status"] = "session_expired" if account.get("points_checked_at") else "not_logged_in"
                    raise RuntimeError(
                        "登录失效，请先重新扫码" if account["status"] == "session_expired" else "未登录，请先微信扫码登录"
                    )
                account["status"] = "logged_in"
                await sync_nickname(name, page)
                # 历史页核对今日是否已签到(此时页面跳转到积分/签到历史页)
                existing = await signin_history_today(page)
                if existing:
                    result.update(status="already_signed", message="今日已签到，积分记录已确认")
                    account["signin_evidence"] = existing
                else:
                    # 先在当前积分页找签到入口, 没有再到首页找
                    button = await first_visible(page, SELECTORS["signin_button"])
                    if button is None:
                        await page.goto(SELECTORS["urls"]["home"], wait_until="domcontentloaded", timeout=45000)
                        await page.wait_for_timeout(1000)
                        button = await first_visible(page, SELECTORS["signin_button"])
                    if button is None:
                        raise RuntimeError("未发现签到入口，且未找到今日签到积分记录；请手动核对网站")
                    await button.click(timeout=10000)
                    # 点击后多次核对, 积分记录写入可能有延迟
                    confirmed = None
                    feedback = ""
                    for _attempt in range(4):
                        await page.wait_for_timeout(2500)
                        try:
                            feedback = " | ".join(await page.locator(SELECTORS["signin_feedback"]).all_inner_texts())
                        except Exception:
                            feedback = ""
                        account["signin_feedback"] = feedback
                        if "已签到" in feedback and "签到成功" not in feedback:
                            confirmed = feedback
                            result.update(status="already_signed", message="今日已签到（页面反馈确认）")
                            account["signin_evidence"] = confirmed
                            break
                        confirmed = await signin_history_today(page)
                        if confirmed:
                            result.update(status="success", message="签到成功，积分记录已确认")
                            account["signin_evidence"] = confirmed
                            break
                    if confirmed is None:
                        raise RuntimeError("未确认签到成功：" + (feedback or "网站没有返回签到反馈"))
                account["signin_date"] = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
            except Exception as exc:
                result.update(status="failed", message=str(exc))
                if "登录失效" in str(exc):
                    account["status"] = "session_expired"
                if page is not None:
                    try:
                        await save_snapshot(name, "signin_fail", page)
                    except Exception:
                        pass
        finally:
            if ctx:
                # 无论结果如何, 复用本次会话刷新积分
                try:
                    if page is not None:
                        await page.goto(SELECTORS["urls"]["signin_history"], wait_until="domcontentloaded", timeout=45000)
                        if await is_logged_in(page):
                            points, raw = await extract_points(page, wait_sec=8)
                            account["points"] = points
                            account["points_raw"] = raw
                            account["points_checked_at"] = _now()
                except Exception as exc:
                    result["points_error"] = str(exc)
                    log(f"[{name}] 签到后积分刷新失败: {exc}")
                try:
                    await ctx.close()
                except Exception:
                    pass
            account["busy"] = False
            account["signin_status"] = result["status"]
            account["signin_message"] = result["message"]
            account["signin_checked_at"] = _now()
            log(f"[{name}] 签到：{result['message']}")
            save_state()
        return result


# ---------------------------------------------------------------- 微信扫码登录
async def login_worker(name: str):
    acc = upsert_account(name)
    acc["cancel_login"] = False
    acc["busy"] = True
    acc["status"] = "login_pending"
    acc["login_since"] = _now()
    save_state()
    async with account_lock(name):
        ctx = None
        try:
            ctx = await launch_account_context(name, headless=False)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(SELECTORS["urls"]["login_check"], wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(2500)
            if await any_page_logged_in(ctx):
                log(f"[{name}] 该账号此前已登录(免登生效), 直接读取积分")
            else:
                # 未登录时 /my/message 会跳到 /site/login, 自动点开微信扫码弹窗
                for p in ctx.pages:
                    try:
                        btn = await first_visible(p, SELECTORS["wechat_login_btn"])
                        if btn is not None and await btn.is_visible():
                            await btn.click()
                            log(f"[{name}] 已打开微信扫码弹窗, 请用微信扫码")
                            break
                    except Exception:
                        continue
                else:
                    log(f"[{name}] 未找到微信扫码按钮, 请在打开的浏览器中手动登录")
            timeout = STATE["config"].get("LOGIN_TIMEOUT_SEC", 300)
            deadline = time.time() + timeout
            ok = False
            while time.time() < deadline:
                if acc.get("cancel_login"):
                    log(f"[{name}] 用户取消登录")
                    break
                if not ctx.pages or all(p.is_closed() for p in ctx.pages):
                    log(f"[{name}] 浏览器被关闭, 登录中止")
                    break
                await asyncio.sleep(2)
                if await any_page_logged_in(ctx):
                    ok = True
                    break
            if ok:
                await sync_nickname(name, page)
                acc["status"] = "logged_in"
                log(f"[{name}] 检测到登录成功, 开始读取积分")
                for authenticated_page in ctx.pages:
                    try:
                        if not authenticated_page.is_closed() and await is_logged_in(authenticated_page):
                            page = authenticated_page
                            break
                    except Exception:
                        continue
                await page.goto(
                    SELECTORS["urls"]["login_check"],
                    wait_until="domcontentloaded",
                    timeout=45000,
                )
                points, raw = await extract_points(page, wait_sec=10)
                if points is None:
                    for url in SELECTORS["urls"].get("points_pages", [])[1:]:
                        try:
                            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                            points, raw = await extract_points(page, wait_sec=10)
                            if points is not None:
                                break
                        except Exception as e:
                            log(f"[{name}] 打开积分备用页失败 {url}: {e}")
                acc["points"] = points
                acc["points_raw"] = raw
                acc["points_checked_at"] = _now()
                if points is None:
                    await save_snapshot(name, "login_points_fail", page)
                    log(f"[{name}] 登录成功但积分未提取到(raw={raw!r}), 快照已存 debug/")
                else:
                    log(f"[{name}] 登录成功, 当前积分={points}")
            elif acc.get("status") == "login_pending":
                acc["status"] = "not_logged_in"
                log(f"[{name}] 登录超时({timeout}s)或已取消, 未检测到登录态")
        except Exception as e:
            log(f"[{name}] 登录流程异常: {traceback.format_exc(limit=3)}")
            if acc.get("status") == "login_pending":
                acc["status"] = "not_logged_in"
        finally:
            if ctx:
                try:
                    await ctx.close()
                except Exception:
                    pass
            acc["busy"] = False
            acc["login_since"] = None
            save_state()
            log(f"[{name}] 登录浏览器已关闭；配置目录 profiles/{name}/，登录是否成功以账号状态为准")


# ---------------------------------------------------------------- 任务提交
async def fill_candidate(page, selector_str: str, value: str) -> bool:
    loc = await first_visible(page, selector_str)
    if loc is None:
        return False
    try:
        await loc.fill(value)
    except Exception:
        try:
            await loc.click()
            await loc.press("Control+a")
            await loc.type(value, delay=20)
        except Exception as e:
            log(f"表单填入失败: {e}")
            return False
    return True


async def submit_task_core(task: dict):
    """执行一条求助任务: 检测积分 -> 填表提交 -> 刷新剩余积分。调用方须持有账号锁。"""
    name = task["account"]
    acc = upsert_account(name)
    log(f"[任务#{task['id']}] 开始执行: {task['title'][:40]}")
    # 1) 提交前必须实时检测该账号积分
    status, points = await check_points_core(name)
    if status != "logged_in":
        _set_task(task, "failed", note="账号未登录/登录失效, 无法提交, 请重新扫码")
        return
    min_pts = STATE["config"].get("MIN_POINTS", 10)
    if points is None:
        _set_task(task, "failed", note="积分无法解析, 已暂停提交(请先用'检测积分'/快照排查)")
        return
    if points < min_pts:
        _set_task(task, "insufficient_points", note=f"当前积分 {points} < 阈值 {min_pts}, 已自动跳过")
        log(f"[任务#{task['id']}] 积分不足({points}<{min_pts}), 已跳过")
        return
    # 2) 打开提交页并填写
    headless = bool(STATE["config"].get("SUBMIT_HEADLESS", False))
    ctx = None
    try:
        ctx = await launch_account_context(name, headless=headless)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        _set_task(task, "submitting")
        await page.goto(SELECTORS["urls"]["submit_form"], wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        if not await is_logged_in(page):
            acc["status"] = "session_expired"
            save_state()
            _set_task(task, "failed", note="提交页检测到未登录, 请重新扫码")
            return
        ok_title = await fill_candidate(page, SELECTORS["form_title_input"], task["title"])
        ok_link = await fill_candidate(page, SELECTORS["form_link_input"], task["link"])
        if not (ok_title and ok_link):
            await save_snapshot(name, f"task{task['id']}_form_fail", page)
            _set_task(task, "failed", note=f"表单输入框未定位到(title={ok_title}, link={ok_link}), 快照已存 debug/")
            log(f"[任务#{task['id']}] 表单定位失败, 请核对 SELECTORS['form_title_input'/'form_link_input']")
            return
        btn = await first_visible(page, SELECTORS["form_submit_btn"])
        if btn is None:
            await save_snapshot(name, f"task{task['id']}_btn_fail", page)
            _set_task(task, "failed", note="提交按钮未定位到, 快照已存 debug/")
            return
        url_before = page.url
        try:
            await btn.click()
        except Exception as e:
            _set_task(task, "failed", note=f"点击提交按钮失败: {e}")
            return
        # 3) 等待可识别的成功标志；仅跳转 URL 不足以证明已提交。
        wait = STATE["config"].get("SUBMIT_SUCCESS_WAIT_SEC", 45)
        deadline = time.time() + wait
        success = False
        while time.time() < deadline:
            await page.wait_for_timeout(300)
            feedbacks = page.locator(SELECTORS["submit_feedback"])
            for feedback_index in range(await feedbacks.count()):
                feedback = feedbacks.nth(feedback_index)
                if not await feedback.is_visible():
                    continue
                text = (await feedback.inner_text()).strip()
                insufficient = any(term in text for term in (
                    "积分不足", "积分不够", "积分不符合最低要求", "悬赏积分超过了您当前拥有的积分"
                ))
                if insufficient:
                    required_match = re.search(r"最低需要\s*(\d+)\s*积分", text)
                    required = int(required_match.group(1)) if required_match else None
                    task["required_points"] = required
                    task["site_feedback"] = text
                    note = f"网站要求最低 {required} 积分，账号当前 {points} 积分，未继续发布" if required else text
                    _set_task(task, "insufficient_points", note=note)
                    log(f"[任务#{task['id']}] {note}")
                    await save_snapshot(name, f"task{task['id']}_insufficient_points", page)
                    return
                if "仍然提交" in text and "返回修改" in text:
                    task["site_feedback"] = text
                    _set_task(task, "failed", note="网站要求额外确认，未继续发布：" + text)
                    return
                if any(term in text for term in ("失败", "错误", "无法发布", "不能发布")):
                    task["site_feedback"] = text
                    _set_task(task, "failed", note="网站返回：" + text)
                    return
            try:
                if (
                    page.url != url_before
                    and "/site/login" not in page.url.lower()
                    and await is_logged_in(page)
                ):
                    success = True
                    break
            except Exception:
                pass
            marker = await first_visible(page, SELECTORS["submit_success_marker"])
            if marker is not None:
                try:
                    marker_text = await marker.inner_text(timeout=1500)
                except Exception:
                    marker_text = ""
                if (
                    any(word in marker_text for word in ("成功", "已提交", "发布完成"))
                    and not any(word in marker_text for word in ("失败", "错误", "不足"))
                ):
                    success = True
                    break
        if success:
            _set_task(task, "submitted", note="已提交, 等待答复")
            log(f"[任务#{task['id']}] 提交成功")
        else:
            await save_snapshot(name, f"task{task['id']}_submit_unknown", page)
            _set_task(task, "failed", note="未检测到提交成功标志, 快照已存 debug/, 请人工核对是否提交成功")
            log(f"[任务#{task['id']}] 提交结果不明(未检测到成功标志)")
    except Exception as e:
        log(f"[任务#{task['id']}] 提交异常: {traceback.format_exc(limit=3)}")
        _set_task(task, "failed", note=f"提交异常: {e}")
    finally:
        if ctx:
            try:
                await ctx.close()
            except Exception:
                pass
        # 4) 提交完成后刷新剩余积分
        try:
            st, pts = await check_points_core(name)
            if st == "logged_in":
                log(f"[任务#{task['id']}] 提交后剩余积分={pts}")
        except Exception as e:
            log(f"[任务#{task['id']}] 提交后积分刷新失败: {e}")
        task["busy"] = False
        save_state()


# ---------------------------------------------------------------- 查答复 / 下载 PDF
async def _download_pdf_from(page, ctx, task: dict, root=None):
    """
    在页面(或 root 定位器内)找 PDF: 优先直链下载, 其次点击型下载按钮。
    返回 (本地绝对路径或None, 备注)。
    """
    base = root if root is not None else page
    # 直链
    for sel in (SELECTORS["pdf_link"], SELECTORS["pdf_link_text"]):
        for s in _cands(sel):
            try:
                loc = base.locator(s).first
                if await loc.count() == 0:
                    continue
                href = await loc.get_attribute("href")
            except Exception:
                continue
            if href and not href.startswith("javascript:"):
                full = urljoin(page.url, href)
                try:
                    resp = await ctx.request.get(full)
                    body = await resp.body()
                except Exception as e:
                    log(f"[任务#{task['id']}] 直链下载失败 {full}: {e}")
                    continue
                ctype = (resp.headers.get("content-type") or "").lower()
                if resp.ok and (body.startswith(b"%PDF") or "application/pdf" in ctype):
                    fname = _pdf_name(task)
                    path = DOWNLOADS_DIR / fname
                    path.write_bytes(body)
                    note = f"已下载 {len(body)} 字节"
                    _record_download(task, str(path), note)
                    return str(path), note
                if "/assist/download" in full and "text/html" in ctype:
                    download_page = await ctx.new_page()
                    async def track_download():
                        while True:
                            try:
                                status = await download_page.locator(SELECTORS["download_status"]).inner_text(timeout=1500)
                                percent = await download_page.locator(SELECTORS["download_percent"]).inner_text(timeout=1500)
                                task["note"] = f"网站下载进度：{status} {percent}；普通线路下载中"
                                task["updated_at"] = _now()
                                save_state()
                            except Exception:
                                pass
                            await asyncio.sleep(4)
                    tracker = asyncio.create_task(track_download())
                    try:
                        # The website retrieves/decrypts the file in its own page
                        # and emits a browser download. Do not treat this HTML as PDF.
                        async with download_page.expect_download(timeout=600000) as event:
                            await download_page.goto(full, wait_until="domcontentloaded", timeout=45000)
                        downloaded = await event.value
                        destination = DOWNLOADS_DIR / _pdf_name(task)
                        await downloaded.save_as(str(destination))
                        with destination.open("rb") as file:
                            if not file.read(5).startswith(b"%PDF"):
                                raise RuntimeError("网站下载的文件不是 PDF")
                        note = f"已通过网站下载页保存 {destination.stat().st_size} 字节；待预览核对"
                        _record_download(task, str(destination), note)
                        return str(destination), note
                    except Exception as exc:
                        log(f"[任务#{task['id']}] 网站下载页未完成：{exc}")
                        await save_snapshot(task['account'], f"task{task['id']}_download_fail", download_page)
                    finally:
                        tracker.cancel()
                        await asyncio.gather(tracker, return_exceptions=True)
                        await download_page.close()
                log(f"[任务#{task['id']}] 链接非PDF内容({resp.status} {ctype}), 换下一个")
    # 点击型下载(页面 JS 触发的下载)
    for s in _cands(SELECTORS["pdf_link_text"]):
        try:
            loc = base.locator(s).first
            if await loc.count() == 0:
                continue
            async with page.expect_download(timeout=30000) as dl:
                await loc.click()
            d = await dl.value
            path = DOWNLOADS_DIR / _pdf_name(task)
            await d.save_as(str(path))
            if not path.read_bytes().startswith(b"%PDF"):
                path.unlink(missing_ok=True)
                log(f"[任务#{task['id']}] 下载按钮返回内容不是 PDF")
                continue
            note = "已下载(点击式)"
            _record_download(task, str(path), note)
            return str(path), note
        except Exception as e:
            log(f"[任务#{task['id']}] 点击下载失败: {e}")
    return None, ""


async def sync_completion(task):
    ctx = None
    try:
        ctx = await launch_account_context(task["account"], headless=True)
        page = await ctx.new_page()
        await page.goto(SELECTORS["urls"]["login_check"], wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(1500)
        await page.goto(task["request_url"], wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(1000)
        if not await is_logged_in(page):
            raise RuntimeError("登录失效，请重新扫码后继续同步结单状态")
        status = (await page.locator(SELECTORS["request_status"]).first.inner_text(timeout=8000)).strip()
        task["site_status"] = status
        task["site_checked_at"] = _now()
        task["sync_error"] = ""
        if status == "已完结":
            task["completed_at"] = task.get("completed_at") or _now()
            _set_task(task, "completed", note="已完成：PDF已下载，科研通已确认采纳并完结")
            log(f"[任务#{task['id']}] 状态同步：科研通已完结，本地已完成")
        else:
            _set_task(task, "downloaded", note=f"PDF已下载；网站状态：{status}；预览核对后点击采纳文件")
    except Exception as exc:
        task["sync_error"] = str(exc)
        log(f"[任务#{task['id']}] 结单状态同步失败：{exc}")
    finally:
        if ctx:
            await ctx.close()
        task["busy"] = False
        save_state()


async def check_reply_core(task: dict):
    """访问消息页, 匹配任务标题, 下载答复 PDF。调用方须持有账号锁。"""
    if task.get("status") == "downloaded" and task.get("pdf_path"):
        existing = (BASE_DIR / task["pdf_path"]).resolve()
        if existing.is_file():
            if task.get("request_url"):
                await sync_completion(task)
            else:
                task["busy"] = False
            return
    name = task["account"]
    acc = upsert_account(name)
    log(f"[任务#{task['id']}] 检查答复 …")
    ctx = None
    try:
        ctx = await launch_account_context(name, headless=True)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(SELECTORS["urls"]["login_check"], wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(3000)
        if not await is_logged_in(page):
            acc["status"] = "session_expired"
            save_state()
            _set_task(task, "failed", note="账号登录失效, 请重新扫码")
            return
        await sync_nickname(name, page)
        acc["status"] = "logged_in"
        if task.get("request_url"):
            await page.goto(task["request_url"], wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(1200)
            if not await is_logged_in(page):
                raise RuntimeError("求助详情页登录已失效，请重新扫码")
            body = await page.locator("body").inner_text()
            task["site_checked_at"] = _now()
            if "等待求助者确认" in body or "请确认该文件是否正确" in body:
                task["site_status"] = "待确认"
            path, note = await _download_pdf_from(page, ctx, task)
            if path:
                task["pdf_path"] = str(Path(path).relative_to(BASE_DIR))
                _set_task(task, "downloaded", note=note + "；文件尚未采纳，可先预览核对")
                log(f"[任务#{task['id']}] 已从求助详情下载 PDF，可点击预览：{task['pdf_path']}")
                return
            await save_snapshot(name, f"task{task['id']}_detail_nopdf", page)
            _set_task(task, "submitted", note="已检查求助详情，暂未获取到 PDF；未自动采纳文件")
            return
        pts, raw = await extract_points(page, wait_sec=8)
        if pts is not None:
            acc["points"] = pts
            acc["points_raw"] = raw
            acc["points_checked_at"] = _now()
        title_key = re.sub(r"[\s\W_]+", "", task["title"]).lower()[:16]
        matched_item = None
        for sel in _cands(SELECTORS["message_item"]):
            try:
                locs = page.locator(sel)
                n = await locs.count()
            except Exception:
                continue
            for i in range(min(n, 40)):
                item = locs.nth(i)
                try:
                    text = re.sub(r"[\s\W_]+", "", await item.inner_text()).lower()
                except Exception:
                    continue
                if title_key and title_key in text:
                    matched_item = item
                    break
            if matched_item is not None:
                break
        if matched_item is None:
            _set_task(task, "submitted", note="暂无匹配答复")
            log(f"[任务#{task['id']}] 未发现答复")
            return
        # 先在消息条目内找下载入口, 没有则跟随条目里的详情链接
        path, note = await _download_pdf_from(page, ctx, task, root=matched_item)
        if path is None:
            link_loc = await first_visible(matched_item, SELECTORS["message_link"])
            href = None
            if link_loc is not None:
                try:
                    href = await link_loc.get_attribute("href")
                except Exception:
                    href = None
            if href and not href.startswith("javascript:"):
                try:
                    await page.goto(urljoin(page.url, href), wait_until="domcontentloaded", timeout=45000)
                    await page.wait_for_timeout(3000)
                    path, note = await _download_pdf_from(page, ctx, task)
                except Exception as e:
                    log(f"[任务#{task['id']}] 打开详情页失败: {e}")
        if path:
            task["pdf_path"] = str(Path(path).relative_to(BASE_DIR))
            _set_task(task, "downloaded", note=note or "已下载")
            log(f"[任务#{task['id']}] PDF 已保存: {task['pdf_path']}")
        else:
            await save_snapshot(name, f"task{task['id']}_reply_nopdf", page)
            _set_task(task, "submitted", note="有答复但未找到PDF下载入口, 快照已存 debug/, 请核对选择器")
    except Exception as e:
        log(f"[任务#{task['id']}] 查答复异常: {traceback.format_exc(limit=3)}")
        _set_task(task, "failed", note=f"查答复异常: {e}")
    finally:
        if ctx:
            try:
                await ctx.close()
            except Exception:
                pass
        task["busy"] = False
        save_state()


# ---------------------------------------------------------------- 后台任务
async def queue_worker():
    while True:
        try:
            await asyncio.sleep(2)
            q = STATE["queue"]
            if q.get("paused"):
                continue
            task = next((t for t in STATE["tasks"] if t["status"] == "pending"), None)
            if task is None:
                continue
            account = get_account(task["account"])
            if account is None:
                _set_task(task, "failed", note="所属账号已不存在")
                continue
            if account.get("busy"):
                continue
            q["running"] = True
            task["busy"] = True
            task["status"] = "submitting"
            save_state()
            try:
                async with account_lock(task["account"]):
                    if q.get("paused"):
                        task["status"] = "pending"
                        task["busy"] = False
                        save_state()
                        continue
                    if task["status"] == "submitting" and task.get("busy"):
                        await submit_task_core(task)
            except Exception as e:
                log(f"[任务#{task['id']}] 队列执行异常: {traceback.format_exc(limit=3)}")
                _set_task(task, "failed", note=f"执行异常: {e}")
                task["busy"] = False
            finally:
                task["busy"] = False
                q["running"] = False
                save_state()
        except Exception as e:
            log(f"队列循环异常: {traceback.format_exc(limit=2)}")
            await asyncio.sleep(5)


async def reply_poller():
    while True:
        try:
            interval = max(10, int(STATE["config"].get("POLL_INTERVAL_SEC", 60)))
            await asyncio.sleep(interval)
            for task in [t for t in STATE["tasks"] if t["status"] in ("submitted", "downloaded") and not t.get("busy")]:
                try:
                    async with account_lock(task["account"]):
                        if task.get("busy"):
                            continue
                        task["busy"] = True
                        await check_reply_core(task)
                except Exception as e:
                    log(f"[任务#{task['id']}] 轮询查答复异常: {traceback.format_exc(limit=2)}")
                    task["busy"] = False
        except Exception as e:
            log(f"轮询循环异常: {traceback.format_exc(limit=2)}")
            await asyncio.sleep(10)


# ---------------------------------------------------------------- FastAPI
class AccountIn(BaseModel):
    name: str


class TaskIn(BaseModel):
    account: str
    title: str
    link: str


class ConfigIn(BaseModel):
    MIN_POINTS: int | None = None
    SUBMIT_HEADLESS: bool | None = None
    POLL_INTERVAL_SEC: int | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_state()
    app.state.qw = asyncio.create_task(queue_worker())
    app.state.rp = asyncio.create_task(reply_poller())
    yield
    for t in (app.state.qw, app.state.rp):
        t.cancel()


app = FastAPI(title="AbleSci 多账号论文求助管理", lifespan=lifespan)


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/state")
async def api_state():
    return {
        "accounts": list(STATE["accounts"].values()),
        "tasks": STATE["tasks"],
        "downloads": STATE.get("downloads", []),
        "queue": STATE["queue"],
        "config": STATE["config"],
        "log": STATE["log"],
        "batch_check_running": STATE.get("batch_check_running", False),
        "selectors": SELECTORS,
        "signin_batch": STATE.get("signin_batch", {}),
    }


@app.post("/api/accounts")
async def add_account(payload: AccountIn):
    name = re.sub(r'[\\/:*?"<>|]', "_", str(payload.name)).strip().rstrip(". ")
    if not name or name in {".", ".."}:
        raise HTTPException(400, "账号名不能为空")
    if len(name) > 80:
        raise HTTPException(400, "账号名最多 80 个字符")
    reserved = {"CON", "PRN", "AUX", "NUL"} | {
        f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
    }
    if name.split(".")[0].upper() in reserved:
        name = "_" + name
    if any(existing.casefold() == name.casefold() for existing in STATE["accounts"]):
        raise HTTPException(400, "账号已存在")
    if (PROFILES_DIR / name).exists() or any(a.get("profile_name", a["name"]).casefold() == name.casefold() for a in STATE["accounts"].values()):
        raise HTTPException(409, "此名称对应已有浏览器配置，请使用其他名称")
    account = upsert_account(name)
    save_state()
    log(f"已添加账号: {name}")
    return {"ok": True, "account": account}


@app.put("/api/accounts/{name}/name")
async def rename_account(name: str, payload: AccountIn):
    account = get_account(name)
    if not account:
        raise HTTPException(404, "账号不存在")
    if account.get("busy") or account_lock(name).locked():
        raise HTTPException(409, "账号正在执行操作，请完成后再修改名称")
    new_name = payload.name.strip()
    if not new_name or len(new_name) > 80 or any(ord(c) < 32 for c in new_name):
        raise HTTPException(400, "请输入 1 到 80 个字符的账号名称")
    if any(key.casefold() == new_name.casefold() and key != name for key in STATE["accounts"]):
        raise HTTPException(409, "账号名称已存在")
    if new_name == name:
        return {"ok": True, "account": account}
    account.setdefault("profile_name", name)
    STATE["accounts"].pop(name)
    account["name"] = new_name
    STATE["accounts"][new_name] = account
    for task in STATE["tasks"]:
        if task.get("account") == name:
            task["account"] = new_name
    for record in STATE.get("downloads", []):
        if record.get("account") == name:
            record["account"] = new_name
    save_state()
    log(f"账号已改名: {name} -> {new_name}，保留原浏览器配置")
    return {"ok": True, "account": account}


@app.delete("/api/accounts/{name}")
async def delete_account(name: str, wipe: bool = False):
    acc = get_account(name)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if acc.get("busy"):
        raise HTTPException(409, "该账号正忙, 稍后再试")
    profile_to_delete = None
    if wipe:
        try:
            profile_to_delete = _account_profile_path(name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    STATE["accounts"].pop(name, None)
    save_state()
    if wipe:
        try:
            shutil.rmtree(profile_to_delete, ignore_errors=True)
            log(f"已删除账号 {name} 及其本地登录态目录 profiles/{name}/")
        except Exception as e:
            log(f"删除 profiles/{name}/ 失败: {e}")
    else:
        log(f"已删除账号 {name} (profiles/{name}/ 登录态保留)")
    return {"ok": True}


@app.post("/api/accounts/{name}/login")
async def start_login(name: str):
    acc = get_account(name)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if acc.get("busy") or acc.get("status") == "login_pending":
        raise HTTPException(409, "该账号正在登录或忙碌中")
    asyncio.create_task(login_worker(name))
    return {"ok": True, "message": "已启动浏览器, 请微信扫码"}


@app.post("/api/accounts/{name}/cancel-login")
async def cancel_login(name: str):
    acc = get_account(name)
    if not acc:
        raise HTTPException(404, "账号不存在")
    acc["cancel_login"] = True
    return {"ok": True}


@app.post("/api/accounts/{name}/check-points")
async def check_points(name: str):
    acc = get_account(name)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if acc.get("busy"):
        raise HTTPException(409, "该账号正忙")
    async def job():
        async with account_lock(name):
            await check_points_core(name)
    asyncio.create_task(job())
    return {"ok": True, "message": "已开始检测"}


class SigninBatchIn(BaseModel):
    accounts: list[str] | None = None


@app.post("/api/accounts/{name}/signin")
async def api_signin(name: str):
    if not get_account(name):
        raise HTTPException(404, "账号不存在")
    return await signin_account(name)


@app.post("/api/signin/batch")
async def api_signin_batch(payload: SigninBatchIn):
    global _signin_batch_task
    if _signin_batch_task and not _signin_batch_task.done():
        raise HTTPException(409, "批量签到正在进行，请等待完成")
    names = list(dict.fromkeys(payload.accounts if payload.accounts is not None else STATE["accounts"].keys()))
    if not names or any(not get_account(name) for name in names):
        raise HTTPException(400, "请选择有效的账号")
    async def worker():
        batch = STATE["signin_batch"]
        try:
            for name in names:
                try:
                    batch["results"].append(await signin_account(name))
                except Exception as exc:
                    # 单个账号异常不能中断其余账号
                    log(f"批量签到 [{name}] 未捕获异常: {traceback.format_exc(limit=2)}")
                    batch["results"].append({"account": name, "status": "failed", "message": f"内部异常: {exc}"})
                save_state()
        finally:
            batch["running"] = False
            batch["finished_at"] = _now()
            save_state()
    STATE["signin_batch"] = {"running": True, "accounts": names, "results": [], "started_at": _now()}
    save_state()
    _signin_batch_task = asyncio.create_task(worker())
    return {"ok": True, "message": f"已启动 {len(names)} 个账号的签到，结果会自动刷新"}


@app.post("/api/accounts/check-all")
async def check_all():
    if STATE.get("batch_check_running"):
        raise HTTPException(409, "批量检测进行中")
    STATE["batch_check_running"] = True
    save_state()
    async def job():
        try:
            for name in list(STATE["accounts"].keys()):
                acc = get_account(name)
                if acc.get("busy"):
                    log(f"[{name}] 正忙, 批量检测跳过")
                    continue
                async with account_lock(name):
                    await check_points_core(name)
        finally:
            STATE["batch_check_running"] = False
            save_state()
            log("全部账号积分检测完成")
    asyncio.create_task(job())
    return {"ok": True, "message": "已开始批量检测"}


@app.post("/api/accounts/{name}/snapshot")
async def snapshot(name: str):
    """调试用: 打开消息页, 保存 HTML/截图, 并返回各候选选择器命中数。"""
    acc = get_account(name)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if acc.get("busy"):
        raise HTTPException(409, "该账号正忙")
    async with account_lock(name):
        acc["busy"] = True
        ctx = None
        try:
            ctx = await launch_account_context(name, headless=True)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(SELECTORS["urls"]["login_check"], wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(4000)
            info = {"logged_in": await is_logged_in(page), "url": page.url, "probe": {}}
            for key in ("logged_in_marker", "logged_out_marker", "points_text",
                        "form_title_input", "form_link_input", "form_submit_btn",
                        "message_item", "pdf_link", "pdf_link_text"):
                for sel in _cands(SELECTORS[key]):
                    try:
                        info["probe"][f"{key} :: {sel}"] = await page.locator(sel).count()
                    except Exception:
                        info["probe"][f"{key} :: {sel}"] = "invalid"
            h, p = await save_snapshot(name, "manual", page)
            info["html"] = h
            info["png"] = p
            log(f"[{name}] 调试快照已保存: {Path(h).name}, {Path(p).name}")
            return info
        finally:
            if ctx:
                try:
                    await ctx.close()
                except Exception:
                    pass
            acc["busy"] = False
            save_state()


@app.post("/api/tasks")
async def add_task(payload: TaskIn):
    if payload.account not in STATE["accounts"]:
        raise HTTPException(404, "账号不存在")
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "论文题目不能为空")
    link = (payload.link or "").strip()
    if not link:
        raise HTTPException(400, "论文链接或 DOI 不能为空")
    if re.fullmatch(r"10\.\d{4,9}/\S+", link, flags=re.IGNORECASE):
        link = f"https://doi.org/{link}"
    parsed_link = urlparse(link)
    if parsed_link.scheme not in {"http", "https"} or not parsed_link.netloc:
        raise HTTPException(400, "论文链接须为 HTTP(S) 地址，也可以输入 DOI")
    task = {
        "id": STATE["next_task_id"],
        "account": payload.account,
        "title": title,
        "link": link,
        "status": "pending",   # pending/submitting/submitted/insufficient_points/downloaded/failed
        "note": "",
        "pdf_path": "",
        "busy": False,
        "created_at": _now(),
        "updated_at": _now(),
    }
    STATE["next_task_id"] += 1
    STATE["tasks"].append(task)
    save_state()
    log(f"[任务#{task['id']}] 已入队: {title[:40]} @ {payload.account}")
    return {"ok": True, "task": task}


@app.post("/api/tasks/{tid}/submit")
async def submit_one(tid: int):
    task = find_task(tid)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.get("busy"):
        raise HTTPException(409, "任务处理中")
    if task["status"] not in ("pending", "failed", "insufficient_points"):
        raise HTTPException(409, f"当前状态({task['status']})不可提交")
    task["busy"] = True
    task["status"] = "submitting"
    save_state()
    async def job():
        try:
            async with account_lock(task["account"]):
                await submit_task_core(task)
        except Exception as e:
            _set_task(task, "failed", note=f"单条提交异常: {e}")
        finally:
            task["busy"] = False
            save_state()
    asyncio.create_task(job())
    return {"ok": True}


@app.post("/api/tasks/{tid}/check-reply")
async def check_reply(tid: int):
    task = find_task(tid)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.get("busy"):
        raise HTTPException(409, "任务处理中")
    task["busy"] = True
    save_state()
    try:
        async with account_lock(task["account"]):
            await check_reply_core(task)
    except Exception as e:
        task["busy"] = False
        _set_task(task, "failed", note=f"查答复异常: {e}")
    return {"ok": True, "task": task}


@app.post("/api/tasks/{tid}/accept")
async def accept_downloaded_pdf(tid: int):
    task = find_task(tid)
    if not task or not task.get("pdf_path"):
        raise HTTPException(400, "请先下载并预览 PDF")
    if task.get("busy"):
        raise HTTPException(409, "任务正在处理")
    if task.get("site_status") == "已采纳":
        return {"ok": True, "task": task}
    name = task["account"]
    async with account_lock(name):
        task["busy"] = True
        ctx = None
        try:
            ctx = await launch_account_context(name, headless=True)
            page = await ctx.new_page()
            await page.goto(SELECTORS["urls"]["login_check"], wait_until="domcontentloaded")
            await page.wait_for_timeout(1500)
            await page.goto(task["request_url"], wait_until="domcontentloaded")
            await page.wait_for_timeout(1200)
            if not await is_logged_in(page):
                raise RuntimeError("登录已失效，请重新扫码")
            notice = page.locator(SELECTORS["site_confirm_button"])
            if await notice.count() and await notice.first.is_visible():
                await notice.first.click()
            button = page.locator(SELECTORS["accept_file_button"])
            if await button.count() != 1:
                raise RuntimeError("未找到唯一的采纳按钮；请核对网站状态")
            await button.click(timeout=10000)
            await page.locator(SELECTORS["site_confirm_button"]).last.click(timeout=10000)
            await page.wait_for_timeout(1500)
            await page.goto(task["request_url"], wait_until="domcontentloaded")
            await page.wait_for_timeout(1000)
            text = await page.locator("body").inner_text()
            if "已完结" not in text and "已采纳" not in text:
                raise RuntimeError("采纳结果未确认，请先在网站核对，不要重复操作")
            task["site_status"] = "已采纳"
            task["site_checked_at"] = _now()
            task["accepted_at"] = _now()
            task["completed_at"] = _now()
            _set_task(task, "completed", note="已完成：PDF已下载、核对并采纳，求助已完结")
            log(f"[任务#{tid}] 已采纳文件，网站已确认完结")
            return {"ok": True, "task": task}
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        finally:
            if ctx:
                await ctx.close()
            task["busy"] = False
            save_state()


@app.post("/api/tasks/{tid}/reset")
async def reset_task(tid: int):
    task = find_task(tid)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.get("busy"):
        raise HTTPException(409, "任务处理中，暂时不能重新入队")
    if task.get("status") not in ("failed", "insufficient_points"):
        raise HTTPException(409, "只有失败或积分不足的任务可以重新入队")
    task["status"] = "pending"
    task["note"] = ""
    task["busy"] = False
    task["updated_at"] = _now()
    save_state()
    log(f"[任务#{tid}] 已重新入队")
    return {"ok": True}


@app.delete("/api/tasks/{tid}")
async def delete_task(tid: int):
    task = find_task(tid)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.get("busy"):
        raise HTTPException(409, "任务处理中, 无法删除")
    STATE["tasks"].remove(task)
    save_state()
    return {"ok": True}


@app.post("/api/queue/start")
async def queue_start():
    STATE["queue"]["paused"] = False
    save_state()
    log("队列已启动/继续")
    return {"ok": True}


@app.post("/api/queue/pause")
async def queue_pause():
    STATE["queue"]["paused"] = True
    save_state()
    log("队列已暂停")
    return {"ok": True}


@app.post("/api/config")
async def set_config(payload: ConfigIn):
    if payload.MIN_POINTS is not None and 0 <= payload.MIN_POINTS <= 10 ** 7:
        STATE["config"]["MIN_POINTS"] = payload.MIN_POINTS
    if payload.SUBMIT_HEADLESS is not None:
        STATE["config"]["SUBMIT_HEADLESS"] = payload.SUBMIT_HEADLESS
    if payload.POLL_INTERVAL_SEC is not None and 10 <= payload.POLL_INTERVAL_SEC <= 86400:
        STATE["config"]["POLL_INTERVAL_SEC"] = payload.POLL_INTERVAL_SEC
    save_state()
    log(f"配置已更新: {STATE['config']}")
    return {"ok": True, "config": STATE["config"]}


@app.get("/preview/{filename}")
async def preview_pdf(filename: str):
    file = (DOWNLOADS_DIR / filename).resolve()
    if file.parent != DOWNLOADS_DIR.resolve() or not file.is_file() or file.suffix.lower() != ".pdf":
        raise HTTPException(404, "PDF 尚未下载或文件不存在")
    return FileResponse(str(file), media_type="application/pdf", filename=filename, content_disposition_type="inline")


@app.get("/downloads/{filename}")
async def serve_pdf(filename: str):
    f = (DOWNLOADS_DIR / filename).resolve()
    if f.parent != DOWNLOADS_DIR.resolve() or not f.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(str(f), media_type="application/pdf", filename=filename)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8000)
