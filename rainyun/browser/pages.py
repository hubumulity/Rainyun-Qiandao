"""页面对象封装。"""

import logging
import re
import time
from typing import Callable

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait

from rainyun.browser.cap import (
    _inject_login_hook,
    _login_server_hint,
    solve_cap_captcha,
    wait_sign_in_result,
)
from rainyun.browser.cookies import save_cookies
from rainyun.browser.locators import XPATH_CONFIG
from rainyun.browser.session import RuntimeContext
from rainyun.browser.urls import build_app_url

logger = logging.getLogger(__name__)
CaptchaHandler = Callable[[RuntimeContext], bool]


class RewardPageBounced(Exception):
    """访问赚取积分页被路由守卫弹回（dashboard/登录页）。

    实测（2026-12-20）：Cookie 恢复的会话能过 dashboard 登录检查，
    但进 /account/reward/earn 被弹回 /dashboard，三种导航方式均如此；
    重新登录后同页正常。此时应清 Cookie 重新登录，而不是在
    dashboard 上跑旧版兜底找不存在的旧卡片结构。
    """

    def __init__(self, current_url: str) -> None:
        super().__init__(current_url)
        self.current_url = current_url


class LoginPage:
    # 作者原版：登录失败时外层（sign_in_rainyun）重试 do_login 一次；
    # 此处把一次完整登录（含重新打开登录页）记为一次尝试，最多两次。
    _LOGIN_MAX_ATTEMPTS = 2
    # 作者原版：提交后等跳转 10 秒；仍在登录页时重新点一次登录按钮，再等 10 秒。
    _LOGIN_JUMP_WAIT_SECONDS = 10

    def __init__(
        self,
        ctx: RuntimeContext,
        captcha_handler: CaptchaHandler,
        cap_handler: CaptchaHandler | None = None,
    ) -> None:
        self.ctx = ctx
        self.captcha_handler = captcha_handler
        # 登录时腾讯滑块和 Cap 两种验证都可能出现，Cap 处理默认用 cap.solve_cap_captcha
        self.cap_handler = cap_handler or solve_cap_captcha

    def check_login_status(self) -> bool:
        """检查是否已登录。"""
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        self.ctx.driver.get(build_app_url(self.ctx.config, "/dashboard"))
        time.sleep(3)
        # 如果跳转到登录页面，说明 cookie 失效
        if "login" in self.ctx.driver.current_url:
            logger.info(f"用户 {user_label} Cookie 已失效，需要重新登录")
            return False
        # 检查是否成功加载 dashboard
        if self.ctx.driver.current_url == build_app_url(self.ctx.config, "/dashboard"):
            logger.info(f"用户 {user_label} Cookie 有效，已登录")
            return True
        return False

    def _submit_login_form(self, user: str, pwd: str, user_label: str) -> bool:
        """作者原版：等登录表单出现，填账号密码，注入登录网络钩子后点登录。"""
        try:
            username = self.ctx.wait.until(EC.visibility_of_element_located((By.NAME, "login-field")))
            password = self.ctx.wait.until(EC.visibility_of_element_located((By.NAME, "login-password")))
            login_button = self.ctx.wait.until(
                EC.element_to_be_clickable((By.XPATH, XPATH_CONFIG["LOGIN_BTN"]))
            )
            username.send_keys(user)
            password.send_keys(pwd)
            # 提交前注入网络钩子，捕获登录接口的响应体，便于定位登录失败原因
            _inject_login_hook(self.ctx.driver)
            login_button.click()
            return True
        except TimeoutException:
            logger.error(f"用户 {user_label} 页面加载超时，请尝试延长超时时间或切换到国内网络环境！")
            return False

    def _handle_login_captcha(self, user_label: str) -> bool:
        """作者原版：同时观察腾讯滑块、Cap 验证码是否出现，以及 URL 是否已离开登录页。

        轮询上限为 config.timeout（作者默认 20 秒），每 0.5 秒查一次。
        Cap 通过后若页面有 OK/确定/确认按钮就点它，找不到则交给后续
        重新提交；腾讯滑块走 captcha_handler。
        """
        try:
            deadline = time.time() + self.ctx.config.timeout
            while time.time() < deadline:
                if self.ctx.driver.find_elements(By.ID, "tcaptcha_iframe_dy"):
                    logger.warning(f"用户 {user_label} 触发腾讯滑块验证码！")
                    self.ctx.driver.switch_to.frame("tcaptcha_iframe_dy")
                    try:
                        if not self.captcha_handler(self.ctx):
                            logger.error(f"用户 {user_label} 登录验证码处理失败")
                            return False
                    finally:
                        self.ctx.driver.switch_to.default_content()
                    logger.info(f"用户 {user_label} 登录验证码处理成功")
                    return True
                if self.ctx.driver.find_elements(By.CSS_SELECTOR, "cap-widget"):
                    logger.warning(f"用户 {user_label} 触发 Cap 人机验证！")
                    if not self.cap_handler(self.ctx):
                        logger.error(f"用户 {user_label} Cap 人机验证处理失败")
                        return False
                    logger.info(f"用户 {user_label} Cap 人机验证处理成功")
                    ok_clicked = self.ctx.driver.execute_script(
                        "const btns=Array.from(document.querySelectorAll('button'));"
                        "const t=btns.find(function(b){"
                        "const x=(b.innerText||'').trim();"
                        "const r=b.getBoundingClientRect();"
                        "return (x==='OK'||x==='确定'||x==='确认')&&!b.disabled&&r.width>0&&r.height>0;});"
                        "if(t){t.click();return true;} return false;"
                    )
                    if ok_clicked:
                        logger.info(f"用户 {user_label} 已点击人机验证弹窗确认按钮")
                    return True
                if "/auth/login" not in self.ctx.driver.current_url:
                    return True
                time.sleep(0.5)
            logger.info(f"用户 {user_label} 未触发登录验证码")
            return True
        finally:
            try:
                self.ctx.driver.switch_to.default_content()
            except Exception:
                pass

    def _wait_login_jump(self, wait_seconds: int | None = None) -> bool:
        """作者原版：等 URL 离开登录页（跳转完成即视为已提交）。"""
        if wait_seconds is None:
            wait_seconds = self._LOGIN_JUMP_WAIT_SECONDS
        deadline = time.time() + wait_seconds
        while time.time() < deadline and "/auth/login" in self.ctx.driver.current_url:
            time.sleep(0.5)
        return "/auth/login" not in self.ctx.driver.current_url

    def _do_login_once(self, user: str, pwd: str, user_label: str) -> bool:
        """作者原版 do_login 的一次完整尝试：打开登录页 → 提交 → 验
        证 → 等跳转 → 仍在登录页则重新点一次登录按钮 → 核对 dashboard。"""
        logger.info(f"用户 {user_label} 发起登录请求")
        self.ctx.driver.get(build_app_url(self.ctx.config, "/auth/login"))
        logger.info(f"用户 {user_label} 当前页面标题: {self.ctx.driver.title}")
        logger.info(f"用户 {user_label} 当前页面URL: {self.ctx.driver.current_url}")

        if not self._submit_login_form(user, pwd, user_label):
            return False
        logger.info(f"用户 {user_label} 正在登录中，耗时较长请稍等……")

        if not self._handle_login_captcha(user_label):
            return False

        self._wait_login_jump()
        # 仍停留在登录页时重新提交一次，兼容前端未接收点击的情况
        if "/auth/login" in self.ctx.driver.current_url:
            logger.warning(f"用户 {user_label} 仍在登录页，尝试重新点击登录按钮...")
            try:
                self.ctx.driver.find_element(
                    By.XPATH, "//button[@type='submit' and contains(., '登')]"
                ).click()
                self._wait_login_jump()
            except Exception as e:
                logger.warning(f"用户 {user_label} 重新点击登录按钮失败: {e}")

        current_url = self.ctx.driver.current_url
        logger.info(f"用户 {user_label} 跳转后URL: {current_url}")
        if "dashboard" not in current_url:
            logger.error(f"用户 {user_label} 登录失败！未跳转到控制台页面")
            logger.error(f"用户 {user_label} 当前URL: {current_url}")
            logger.error(
                f"用户 {user_label} 服务端响应: "
                f"{_login_server_hint(self.ctx.driver) or '（未捕获到登录接口响应）'}"
            )
            return False

        try:
            user_elem = self.ctx.driver.find_element(
                By.XPATH, '//*[@id="app"]/div[1]/nav/div[1]/ul/div[6]/li/a/div/div/p'
            )
            logger.info(f"用户 {user_label} 账号登录成功: {user_elem.text.strip()}")
        except Exception:
            logger.info(f"用户 {user_label} 登录成功！")
        return True

    def login(self, user: str, pwd: str) -> bool:
        """执行登录流程。作者原版：登录失败重试一次，规避偶发的渲染/网络抖动。"""
        user_label = self.ctx.config.display_name or user
        for attempt in range(1, self._LOGIN_MAX_ATTEMPTS + 1):
            if self._do_login_once(user, pwd, user_label):
                save_cookies(self.ctx.driver, self.ctx.config)
                return True
            if attempt < self._LOGIN_MAX_ATTEMPTS:
                logger.warning(f"用户 {user_label} 登录失败，准备重试一次...")
                time.sleep(3)

        logger.error(f"用户 {user_label} 登录超时或失败！当前 URL: {self.ctx.driver.current_url}")
        return False


class RewardPage:
    _REWARD_PAGE_PATH = "/account/reward/earn"
    _REWARD_PAGE_URL_WAIT_SECONDS = 8
    _REWARD_PAGE_MENU_XPATH = "//a[contains(@href, '/account/reward/earn')]"
    _DAILY_SIGN_CLAIM_TEXTS = ("领取奖励", "去完成", "去签到")
    _DAILY_SIGN_CLAIM_XPATH = "//*[self::a or self::button][contains(normalize-space(.), '领取奖励') or contains(normalize-space(.), '去完成') or contains(normalize-space(.), '去签到')]"
    # 只在“每日签到”模块内匹配这些文案，避免“已完成”在其他任务卡片出现导致误判
    _DAILY_SIGN_DONE_PATTERNS = ("已完成", "已领取", "已签到", "明日再来")
    _DAILY_SIGN_SECTION_WAIT_SECONDS = 25
    _DAILY_SIGN_DONE_WAIT_SECONDS = 12

    def __init__(
        self,
        ctx: RuntimeContext,
        captcha_handler: CaptchaHandler,
        relogin_handler: Callable[[], bool] | None = None,
    ) -> None:
        self.ctx = ctx
        self.captcha_handler = captcha_handler
        # 赚取积分页被弹回时清 Cookie 重新登录的回调（调用方注入，
        # 内部应 delete_all_cookies 后走 LoginPage.login，成功会
        # 覆盖保存新 Cookie）。未注入时弹回直接报错。
        self.relogin_handler = relogin_handler

    def _page_text_excerpt(self, limit: int = 200) -> str:
        """当前页面可见文字摘要，用于导航失败诊断。"""
        try:
            text = self.ctx.driver.execute_script(
                "return document.body ? document.body.innerText : '';"
            ) or ""
        except Exception:
            return ""
        return re.sub(r"\s+", " ", str(text)).strip()[:limit]

    def _wait_reward_page_url(self, timeout: int | None = None) -> bool:
        if timeout is None:
            timeout = self._REWARD_PAGE_URL_WAIT_SECONDS
        wait = WebDriverWait(self.ctx.driver, timeout, poll_frequency=0.5)
        try:
            return bool(wait.until(EC.url_contains(self._REWARD_PAGE_PATH)))
        except TimeoutException:
            return False

    def _click_reward_menu_link(self) -> bool:
        """优先通过站内菜单跳转奖励页，避免直接重载被守卫重定向。"""

        try:
            links = self.ctx.driver.find_elements(By.XPATH, self._REWARD_PAGE_MENU_XPATH)
        except Exception:
            return False
        if not links:
            return False

        visible_links: list = []
        hidden_links: list = []
        for link in links:
            try:
                if link.is_displayed() and link.is_enabled():
                    visible_links.append(link)
                else:
                    hidden_links.append(link)
            except Exception:
                hidden_links.append(link)

        for link in [*visible_links, *hidden_links]:
            try:
                link.click()
                return True
            except Exception:
                try:
                    self.ctx.driver.execute_script("arguments[0].click();", link)
                    return True
                except Exception:
                    continue
        return False

    def open(self) -> bool:
        """打开奖励页；按“菜单点击→直接 URL→JS 跳转”顺序尝试。"""

        target_url = build_app_url(self.ctx.config, self._REWARD_PAGE_PATH)
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        before_url = self.ctx.driver.current_url

        clicked = self._click_reward_menu_link()
        if clicked and self._wait_reward_page_url():
            logger.info("用户 %s 通过站内菜单进入奖励页", user_label)
            return True

        self.ctx.driver.get(target_url)
        if self._wait_reward_page_url():
            logger.info("用户 %s 通过直接 URL 进入奖励页", user_label)
            return True

        fallback_url = f"{target_url}?_ts={int(time.time() * 1000)}"
        try:
            self.ctx.driver.execute_script("window.location.assign(arguments[0]);", fallback_url)
        except Exception:
            self.ctx.driver.get(fallback_url)

        if self._wait_reward_page_url(timeout=max(self._REWARD_PAGE_URL_WAIT_SECONDS, 10)):
            logger.info("用户 %s 通过 JS 跳转进入奖励页", user_label)
            return True

        logger.warning(
            "用户 %s 奖励页导航未命中: from=%s, target=%s, current=%s, menu_clicked=%s",
            user_label,
            before_url,
            target_url,
            self.ctx.driver.current_url,
            clicked,
        )
        return False

    def _wait_daily_sign_section_ready(self, timeout: int | None = None) -> bool:
        """等待“每日签到”模块就绪。

        兼容 SPA 延迟渲染与局部结构调整：
        1) 优先等待新版签到任务按钮 button.daily-check-in-task
        2) 再等标准 header/card 定位
        3) 兜底等待“每日签到”文本 + 可领取按钮同时出现

        注意：新版页面可能根本没有旧版 card-header 结构（实测日志：
        每日签到文本存在、header_count=0、claim_button_count=0），
        若只认旧结构会在此卡死，永远走不到新版签到流程。
        """

        if timeout is None:
            timeout = max(self._DAILY_SIGN_SECTION_WAIT_SECONDS, self.ctx.config.timeout)

        wait = WebDriverWait(self.ctx.driver, timeout, poll_frequency=0.5)

        def _probe(driver) -> bool:
            if driver.find_elements(By.CSS_SELECTOR, XPATH_CONFIG["SIGN_IN_TASK_BTN"]):
                return True
            if driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_HEADER"]):
                return True
            if driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_CARD"]):
                return True

            has_daily_sign_span = bool(
                driver.find_elements(By.XPATH, "//span[contains(normalize-space(.), '每日签到')]")
            )
            has_claim_button = bool(driver.find_elements(By.XPATH, self._DAILY_SIGN_CLAIM_XPATH))
            return has_daily_sign_span and has_claim_button

        try:
            return bool(wait.until(lambda driver: _probe(driver)))
        except TimeoutException:
            return False

    def _get_daily_sign_header_text(self) -> str:
        """读取“每日签到”卡片头部可见文本。

        注意：必须限定在每日签到模块范围内匹配，避免全页扫文案导致误判。
        """

        try:
            elements = self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_HEADER"])
            if not elements:
                return ""
            header = elements[0]
            raw_text = (header.get_attribute("innerText") or header.text or "").strip()
            return re.sub(r"\s+", " ", raw_text).strip()
        except Exception:
            return ""

    def _get_daily_sign_card_text(self) -> str:
        """读取“每日签到”卡片可见文本（用于失败诊断）。"""

        try:
            elements = self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_CARD"])
            if not elements:
                return ""
            card = elements[0]
            raw_text = (card.get_attribute("innerText") or card.text or "").strip()
            return re.sub(r"\s+", " ", raw_text).strip()
        except Exception:
            return ""

    def _get_daily_sign_snapshot(self) -> dict[str, str | int]:
        """采集每日签到模块的调试快照，用于定位偶发误判。"""

        header_text = self._get_daily_sign_header_text()
        card_text = self._get_daily_sign_card_text()
        try:
            header_count = len(self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_HEADER"]))
        except Exception:
            header_count = -1
        try:
            button_count = len(self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_BTN"]))
        except Exception:
            button_count = -1

        try:
            daily_sign_span_count = len(
                self.ctx.driver.find_elements(By.XPATH, "//span[contains(normalize-space(.), '每日签到')]")
            )
        except Exception:
            daily_sign_span_count = -1

        try:
            claim_button_count = len(self.ctx.driver.find_elements(By.XPATH, self._DAILY_SIGN_CLAIM_XPATH))
        except Exception:
            claim_button_count = -1

        try:
            sign_task_count = len(
                self.ctx.driver.find_elements(By.CSS_SELECTOR, XPATH_CONFIG["SIGN_IN_TASK_BTN"])
            )
        except Exception:
            sign_task_count = -1

        try:
            badge_text = self.ctx.driver.execute_script(
                "const b=document.querySelector('button.daily-check-in-task .badge');"
                "return b?b.innerText.trim():'';"
            )
        except Exception:
            badge_text = ""

        try:
            page_source = self.ctx.driver.page_source or ""
            has_daily_sign_text = "yes" if "每日签到" in page_source else "no"
        except Exception:
            has_daily_sign_text = "unknown"

        current_url = (self.ctx.driver.current_url or "").strip()
        title = (self.ctx.driver.title or "").strip()
        return {
            "header_count": header_count,
            "button_count": button_count,
            "daily_sign_span_count": daily_sign_span_count,
            "claim_button_count": claim_button_count,
            "sign_task_count": sign_task_count,
            "sign_task_badge": badge_text,
            "has_daily_sign_text": has_daily_sign_text,
            "current_url": current_url,
            "title": title[:80],
            "header_text": header_text,
            "card_excerpt": card_text[:180],
        }

    def _detect_daily_sign_done_pattern(self) -> str | None:
        header_text = self._get_daily_sign_header_text()
        for pattern in self._DAILY_SIGN_DONE_PATTERNS:
            if pattern in header_text:
                return pattern
        return None

    def _wait_daily_sign_done_pattern(self, timeout: int | None = None) -> str | None:
        if timeout is None:
            timeout = self._DAILY_SIGN_DONE_WAIT_SECONDS
        wait = WebDriverWait(self.ctx.driver, timeout, poll_frequency=0.5)
        try:
            return wait.until(lambda driver: self._detect_daily_sign_done_pattern() or False)
        except TimeoutException:
            return None

    def _log_points_after_sign(self, start_points: int) -> tuple[int | None, int | None]:
        """签到成功后等 60 秒再查积分：雨云后台有缓存延迟，立即查会误报 +0。"""
        logger.info("签到完成后延时 60 秒等待后台缓存更新...")
        time.sleep(60)
        return self._log_points(start_points)

    def _try_new_sign_in(self, start_points: int) -> dict | None:
        """新版签到流程，作者原版（LMTXQ/Rainyun-QingLong do_sign_in）：
        打开奖励页 → button.daily-check-in-task（看 .badge）→ 弹窗选
        「500 积分」→ 直接调 solve_cap_captcha → 等 badge/弹窗状态确认。
        返回 None 表示已在赚取积分页但页面上没有新版签到按钮，调用方
        应走旧版兜底流程；若访问积分页被弹回 dashboard/登录页则抛
        RewardPageBounced，由调用方清 Cookie 重新登录后重试；
        其余失败直接抛异常（作者签到失败不重试、不刷新、不回退旧流程）。
        """
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        logger.info("🌐 访问赚取积分页: https://app.rainyun.com/account/reward/earn")
        self.ctx.driver.get(build_app_url(self.ctx.config, self._REWARD_PAGE_PATH))
        self.ctx.driver.implicitly_wait(5)
        logger.info(f"用户 {user_label} 当前页面URL: {self.ctx.driver.current_url}")
        logger.info(f"用户 {user_label} 当前页面标题: {self.ctx.driver.title}")

        logger.info(f"用户 {user_label} 查找每日签到按钮...")
        try:
            sign_btn = self.ctx.wait.until(
                EC.element_to_be_clickable(
                    (By.CSS_SELECTOR, XPATH_CONFIG["SIGN_IN_TASK_BTN"])
                )
            )
        except TimeoutException:
            current_url = self.ctx.driver.current_url or ""
            if self._REWARD_PAGE_PATH not in current_url:
                logger.warning(
                    "用户 %s 访问赚取积分页被弹回: current=%s, page_text=%s",
                    user_label,
                    current_url,
                    self._page_text_excerpt(),
                )
                raise RewardPageBounced(current_url)
            logger.info(f"用户 {user_label} 未找到新版签到按钮，走旧版兜底流程")
            return None

        badge = sign_btn.find_element(By.CSS_SELECTOR, ".badge")
        status_text = badge.text.strip()
        logger.info(f"用户 {user_label} 签到状态: {status_text}")
        if status_text != "去签到":
            logger.info(f"用户 {user_label} {status_text}，无需重复签到")
            current_points, earned = self._log_points(start_points)
            return {
                "status": "already_signed",
                "current_points": current_points,
                "earned": earned,
            }

        logger.info(f"用户 {user_label} 点击每日签到，打开奖励选择弹窗")
        self.ctx.driver.execute_script(
            "arguments[0].scrollIntoView({block:'center'});", sign_btn
        )
        sign_btn.click()

        # 选择今日奖励：500 积分
        logger.info(f"用户 {user_label} 等待奖励选择弹窗...")
        try:
            reward_btn = self.ctx.wait.until(
                EC.element_to_be_clickable((By.XPATH, XPATH_CONFIG["REWARD_BTN_500"]))
            )
        except TimeoutException:
            logger.error(f"用户 {user_label} 签到元素定位超时（页面结构可能再次变化）")
            raise Exception("签到元素定位超时（页面结构可能再次变化）")
        logger.info(f"用户 {user_label} 选择奖励: 500 积分")
        reward_btn.click()

        # 处理 Cap 人机验证：作者原版直接调 solve_cap_captcha，它内部等
        # 组件出现；不先轮询、不点弹窗确认按钮、不做腾讯滑块兜底。
        logger.info(f"用户 {user_label} 触发人机验证")
        if not solve_cap_captcha(self.ctx):
            logger.error(f"用户 {user_label} 人机验证失败")
            raise Exception("人机验证失败")

        # 等待签到结果
        logger.info(f"用户 {user_label} 等待签到结果...")
        if not wait_sign_in_result(self.ctx):
            logger.error(f"用户 {user_label} 签到结果确认失败（状态未变更）")
            raise Exception("签到结果确认失败（状态未变更）")

        logger.info(f"用户 {user_label} 签到奖励领取成功")
        current_points, earned = self._log_points_after_sign(start_points)
        return {
            "status": "signed",
            "current_points": current_points,
            "earned": earned,
        }

    def handle_daily_reward(self, start_points: int) -> dict:
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        # 新版主路径（作者原版）：选奖励 + Cap 验证；页面上没有新版按钮
        # 时返回 None，再走下面的旧版兜底流程。访问积分页被弹回
        # dashboard/登录页说明 Cookie 会话半失效：清 Cookie 重新登录
        # 后重试新版主路径一次，仍弹回则快速失败，不跑旧版兜底。
        try:
            new_result = self._try_new_sign_in(start_points)
        except RewardPageBounced as bounced:
            if self.relogin_handler is None:
                raise Exception(
                    "赚取积分页被重定向到 "
                    f"{bounced.current_url}，Cookie 会话可能已半失效"
                ) from bounced
            logger.warning(
                "用户 %s 赚取积分页被弹回（%s），清 Cookie 重新登录后重试",
                user_label,
                bounced.current_url,
            )
            if not self.relogin_handler():
                raise Exception("赚取积分页被弹回后重新登录失败") from bounced
            try:
                new_result = self._try_new_sign_in(start_points)
            except RewardPageBounced as bounced_again:
                raise Exception(
                    "重新登录后赚取积分页仍被重定向到 "
                    f"{bounced_again.current_url}，页面文字: {self._page_text_excerpt()}"
                ) from bounced_again
        if new_result is not None:
            return new_result

        opened = self.open()
        if not opened:
            # 不在赚取积分页时旧版兜底只会白等（实测在 dashboard 上
            # 找旧卡片结构耗一分多钟），直接带页面文字快速失败。
            raise Exception(
                "未能进入赚取积分页（当前 URL: "
                f"{self.ctx.driver.current_url}），页面文字: {self._page_text_excerpt()}"
            )

        if not self._wait_daily_sign_section_ready():
            snapshot = self._get_daily_sign_snapshot()
            logger.warning(
                "用户 %s 奖励页首次加载未就绪，尝试刷新重试: url=%s, title=%s, header_count=%s, daily_sign_span_count=%s, claim_button_count=%s, sign_task_count=%s, sign_task_badge=%s, has_daily_sign_text=%s",
                user_label,
                snapshot["current_url"],
                snapshot["title"],
                snapshot["header_count"],
                snapshot["daily_sign_span_count"],
                snapshot["claim_button_count"],
                snapshot["sign_task_count"],
                snapshot["sign_task_badge"],
                snapshot["has_daily_sign_text"],
            )
            self.ctx.driver.refresh()
            if not self._wait_daily_sign_section_ready(timeout=max(self.ctx.config.timeout, 15)):
                snapshot = self._get_daily_sign_snapshot()
                logger.error(
                    "用户 %s 奖励页加载诊断: url=%s, title=%s, header_count=%s, button_count=%s, daily_sign_span_count=%s, claim_button_count=%s, sign_task_count=%s, sign_task_badge=%s, has_daily_sign_text=%s, header_text=%s, card_excerpt=%s",
                    user_label,
                    snapshot["current_url"],
                    snapshot["title"],
                    snapshot["header_count"],
                    snapshot["button_count"],
                    snapshot["daily_sign_span_count"],
                    snapshot["claim_button_count"],
                    snapshot["sign_task_count"],
                    snapshot["sign_task_badge"],
                    snapshot["has_daily_sign_text"],
                    snapshot["header_text"],
                    snapshot["card_excerpt"],
                )
                # 就绪检查没通过也别直接判死刑的旧逻辑已随作者原版主路径前移而
                # 失效：新版流程在 handle_daily_reward 开头已试过并返回了 None
                #（无新版按钮），此处直接报加载超时。
                raise Exception("奖励页加载超时：未找到每日签到模块，可能页面结构已变更")

        done_pattern = self._detect_daily_sign_done_pattern()
        if done_pattern:
            logger.info(
                f":down_arrow: 用户 {user_label} 今日已签到（每日签到模块检测到：{done_pattern}），跳过签到流程"
            )
            current_points, earned = self._log_points(start_points)
            return {
                "status": "already_signed",
                "current_points": current_points,
                "earned": earned,
            }

        # 新版主路径已在 handle_daily_reward 开头试过（返回 None 才走到
        # 这里），下面是页面上没有新版按钮时的旧版兜底流程。
        try:
            # 使用显式等待寻找可点击按钮（只针对“每日签到”模块内的领取按钮）
            earn = self.ctx.wait.until(EC.element_to_be_clickable((By.XPATH, XPATH_CONFIG["SIGN_IN_BTN"])))
            logger.info(f"用户 {user_label} 点击领取奖励")
            try:
                earn.click()
            except Exception:
                # 兜底：遇到遮罩/重渲染导致 click 失败时尝试 JS 点击
                self.ctx.driver.execute_script("arguments[0].click();", earn)
        except TimeoutException:
            done_pattern = self._detect_daily_sign_done_pattern()
            if done_pattern:
                logger.info(
                    f":down_arrow: 用户 {user_label} 今日已签到（每日签到模块检测到：{done_pattern}），跳过签到流程"
                )
                current_points, earned = self._log_points(start_points)
                return {
                    "status": "already_signed",
                    "current_points": current_points,
                    "earned": earned,
                }

            snapshot = self._get_daily_sign_snapshot()
            logger.error(
                "用户 %s 签到按钮诊断: header_count=%s, button_count=%s, sign_task_count=%s, header_text=%s, card_excerpt=%s",
                user_label,
                snapshot["header_count"],
                snapshot["button_count"],
                snapshot["sign_task_count"],
                snapshot["header_text"],
                snapshot["card_excerpt"],
            )
            header_text = self._get_daily_sign_header_text()
            if any(claim_text in header_text for claim_text in self._DAILY_SIGN_CLAIM_TEXTS):
                raise Exception("未找到每日签到按钮（模块仍显示可领取），可能是页面渲染延迟或结构变更")
            raise Exception("未找到每日签到按钮，且未检测到已签到状态，可能页面结构已变更")

        logger.info(f"用户 {user_label} 处理验证码")
        try:
            self.ctx.wait.until(EC.frame_to_be_available_and_switch_to_it((By.ID, "tcaptcha_iframe_dy")))
            if not self.captcha_handler(self.ctx):
                logger.error(
                    f"用户 {user_label} 验证码重试次数过多，签到失败。当前页面状态: {self.ctx.driver.current_url}"
                )
                raise Exception("验证码识别重试次数过多，签到失败")
        except TimeoutException:
            # 极少数情况下可能不触发验证码：直接走状态判定，避免无意义失败
            logger.info(f"用户 {user_label} 未触发验证码")
        finally:
            self.ctx.driver.switch_to.default_content()

        done_pattern = self._wait_daily_sign_done_pattern()
        if not done_pattern:
            header_text = self._get_daily_sign_header_text()
            snapshot = self._get_daily_sign_snapshot()
            logger.error(
                "用户 %s 签到后状态诊断: header_count=%s, button_count=%s, sign_task_count=%s, header_text=%s, card_excerpt=%s",
                user_label,
                snapshot["header_count"],
                snapshot["button_count"],
                snapshot["sign_task_count"],
                snapshot["header_text"],
                snapshot["card_excerpt"],
            )
            if any(claim_text in header_text for claim_text in self._DAILY_SIGN_CLAIM_TEXTS):
                raise Exception("验证码处理后每日签到仍显示可领取，未检测到完成状态，签到可能失败")
            raise Exception("验证码处理结束后未检测到每日签到完成状态，可能页面结构已变更")

        current_points, earned = self._log_points_after_sign(start_points)
        logger.info(f"用户 {user_label} 签到成功（每日签到模块检测到：{done_pattern}）")
        return {
            "status": "signed",
            "current_points": current_points,
            "earned": earned,
        }

    def get_user_points_by_local(self) -> int:
        """作者原版 get_user_points_by_local：从奖励页 h3 读积分。

        新页面结构：积分 h3 文本形如 "43,284 分  提现¥"；仅按 contains(., '分')
        会命中「积分」等纯标题（无数字），translate 将数字统一映射为 0
        再判断是否含 0，即可筛出含数字的积分节点。
        """
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        logger.info("🌐 访问赚取积分页: https://app.rainyun.com/account/reward/earn")
        self.ctx.driver.get(build_app_url(self.ctx.config, self._REWARD_PAGE_PATH))
        self.ctx.driver.implicitly_wait(5)
        points_elem = self.ctx.wait.until(EC.presence_of_element_located(
            (By.XPATH, "//h3[contains(., '分') and contains(translate(., '0123456789', '0000000000'), '0')]")
        ))
        # 积分数字由接口返回后渲染，元素出现时文本可能仍是空串，等文本真正含数字再取值
        self.ctx.wait.until(lambda d: re.findall(r"\d+", points_elem.text))
        current_points = int("".join(re.findall(r"\d+", points_elem.text)))
        logger.info(
            f"用户 {user_label} 当前积分: {current_points} "
            f"（约 {current_points / self.ctx.config.points_to_cny_rate:.2f} 元）"
        )
        return current_points

    def _log_points(self, start_points: int) -> tuple[int | None, int | None]:
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        try:
            current_points = self.ctx.api.get_user_points()
        except Exception:
            # 作者原版：未配 API Key 或 API 查积分失败时走页面识别
            try:
                current_points = self.get_user_points_by_local()
            except Exception:
                logger.info(f"用户 {user_label} 无法通过 API 获取当前积分信息")
                return None, None
        earned = current_points - start_points
        logger.info(
            f"用户 {user_label} 当前剩余积分: {current_points} (本次获得 {earned} 分) | 约为 {current_points / self.ctx.config.points_to_cny_rate:.2f} 元"
        )
        return current_points, earned
