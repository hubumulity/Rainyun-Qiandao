"""浏览器会话封装。"""

import atexit
import hashlib
import logging
import os
import random
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime

import ddddocr
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.support.wait import WebDriverWait

from rainyun.api.client import RainyunAPI
from rainyun.config import Config

logger = logging.getLogger(__name__)


@dataclass
class RuntimeContext:
    driver: WebDriver
    wait: WebDriverWait
    ocr: ddddocr.DdddOcr
    det: ddddocr.DdddOcr
    temp_dir: str
    api: RainyunAPI
    config: Config


class BrowserSession:
    def __init__(self, config: Config, debug: bool, linux: bool) -> None:
        self.config = config
        self.debug = debug
        self.linux = linux
        self.driver = None
        self.wait = None
        self.temp_dir = None

    def start(self) -> tuple[WebDriver, WebDriverWait, str]:
        driver = self._init_selenium()
        # 作者原版：初始化后清掉全部 cookies，再由调用方按需加载
        try:
            driver.delete_all_cookies()
        except Exception:
            pass
        self._apply_stealth(driver)
        wait = WebDriverWait(driver, self.config.timeout)
        temp_dir = tempfile.mkdtemp(prefix="rainyun-")
        self.driver = driver
        self.wait = wait
        self.temp_dir = temp_dir
        return driver, wait, temp_dir

    def close(self) -> None:
        if not self.driver:
            return
        try:
            self.driver.quit()
        except Exception:
            pass

    def _start_xvfb(self) -> None:
        """干净模式需要虚拟显示：启动 Xvfb :99，退出时回收，避免进程残留。"""
        if os.environ.get("DISPLAY"):
            logger.info(f"复用已有显示: {os.environ.get('DISPLAY')}")
            return
        try:
            xvfb_proc = subprocess.Popen(
                ["Xvfb", ":99", "-screen", "0", "1920x1080x24"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            atexit.register(lambda: xvfb_proc.terminate() if xvfb_proc.poll() is None else None)
            os.environ["DISPLAY"] = ":99"
            time.sleep(1.5)
            logger.info("已启动 Xvfb 虚拟显示 (:99)")
        except FileNotFoundError:
            logger.warning("未找到 Xvfb，回退到无头模式（Cap 验证可能失败，请安装 xvfb）")

    @staticmethod
    def _get_random_user_agent(account_id: str) -> str:
        """作者原版：按当前时间推算 Chrome 版本，基于账号确定性选择 UA。

        同一账号每次得到相同 UA，不同账号不同，避免写死版本号暴露自动化特征。
        仅旧模式（非干净模式）使用；干净模式用 Chrome 原生 UA。
        """
        # Chrome 100 发布于 2022-03-29，约每 32 天一个大版本
        base_date = datetime(2022, 3, 29).date()
        current_ver = 100 + (datetime.now().date() - base_date).days // 32
        user_agents = [
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver}.0.0.0 Safari/537.36",
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver - 1}.0.0.0 Safari/537.36",
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver - 2}.0.0.0 Safari/537.36",
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{current_ver - 10}.0) Gecko/20100101 Firefox/{current_ver - 10}.0",
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver}.0.0.0 Safari/537.36 Edg/{current_ver}.0.0.0",
        ]
        seed = int(hashlib.md5(account_id.encode()).hexdigest()[:8], 16)
        return random.Random(seed).choice(user_agents)

    def _init_selenium(self) -> WebDriver:
        ops = Options()
        ops.add_argument("--no-sandbox")
        ops.add_argument("--disable-dev-shm-usage")
        ops.add_argument("--disable-blink-features=AutomationControlled")
        ops.add_experimental_option("excludeSwitches", ["enable-automation"])
        ops.add_experimental_option("useAutomationExtension", False)
        # 禁用后台节流：Cap 人机验证的 instrumentation 脚本跑在隐藏 iframe 中，
        # 无头模式下隐藏页面/iframe 的定时器会被节流，导致脚本 20 秒内无法应答
        ops.add_argument("--disable-background-timer-throttling")
        ops.add_argument("--disable-backgrounding-occluded-windows")
        ops.add_argument("--disable-renderer-backgrounding")
        ops.add_argument("--disable-features=CalculateNativeWinOcclusion")
        if self.debug:
            ops.add_experimental_option("detach", True)
        clean_browser = getattr(self.config, "clean_browser", True)
        if clean_browser:
            # 干净模式：Xvfb 有头渲染，窗口 1280x900（常见 Xvfb 屏幕内尺寸，
            # 避免触发 Cap 的 window_exceeds_screen），使用 Chrome 原生 UA
            self._start_xvfb()
            if not os.environ.get("DISPLAY"):
                logger.warning("干净模式需要 DISPLAY/Xvfb，Chrome 可能无法启动")
            ops.add_argument("--window-size=1280,900")
            logger.info("已启用干净浏览器模式（不做指纹伪装）")
        elif self.linux:
            ops.add_argument("--headless")
            ops.add_argument("--disable-gpu")
            ops.add_argument("--window-size=1920,1080")
            # 作者原版：旧模式用按账号确定性生成的 UA
            user_agent = self._get_random_user_agent(self.config.rainyun_user or "")
            ops.add_argument(f"--user-agent={user_agent}")
            logger.info("已启用旧模式（无头+stealth，仅备用，Cap 可能失败）")
        if self.linux:
            # 低配模式：适用于 1核1G 小鸡
            if self.config.chrome_low_memory:
                user = self.config.display_name or self.config.rainyun_user
                prefix = f"用户 {user} " if user else ""
                logger.info(f"{prefix}启用 Chrome 低内存模式")
                # 注意：--single-process 在 Docker 容器中容易导致崩溃，不使用
                ops.add_argument("--disable-extensions")
                ops.add_argument("--disable-background-networking")
                ops.add_argument("--disable-sync")
                ops.add_argument("--disable-translate")
                ops.add_argument("--disable-default-apps")
                ops.add_argument("--no-first-run")
                ops.add_argument("--disable-software-rasterizer")
                ops.add_argument("--js-flags=--max-old-space-size=256")
            # 设置 Chromium 二进制路径（支持 ARM 和 AMD64）
            if self.config.chrome_bin and os.path.exists(self.config.chrome_bin):
                ops.binary_location = self.config.chrome_bin
            # 容器环境使用系统 chromedriver
            driver_path = self.config.chromedriver_path
            if not os.path.exists(driver_path):
                candidates = [
                    "/usr/bin/chromedriver",
                    "/usr/local/bin/chromedriver",
                    "/usr/lib/chromium/chromedriver",
                    "/usr/lib/chromium-browser/chromedriver",
                ]
                for candidate in candidates:
                    if os.path.exists(candidate):
                        driver_path = candidate
                        break
            if os.path.exists(driver_path):
                return webdriver.Chrome(service=Service(driver_path), options=ops)
            return webdriver.Chrome(service=Service("./chromedriver"), options=ops)
        return webdriver.Chrome(service=Service("chromedriver.exe"), options=ops)

    def _apply_stealth(self, driver: WebDriver) -> None:
        """按浏览器模式注入反检测脚本，参考 LMTXQ/Rainyun-QingLong。
        干净模式（clean_browser=true，默认）：不注入 stealth/指纹脚本，
        因为 Cap 会把这类篡改判定为自动化；只清理 ChromeDriver 注入的
        cdc_ / $cdc_ 标记。旧模式：注入 stealth.min.js。"""
        if getattr(self.config, "clean_browser", True):
            cleanup_js = """
            (function () {
              function clean() {
                try {
                  Object.keys(window).forEach(function (k) {
                    if (k.indexOf('cdc_') === 0 || k.indexOf('$cdc_') === 0) {
                      try { delete window[k]; } catch (e) {}
                    }
                  });
                } catch (e) {}
                try {
                  Object.keys(document).forEach(function (k) {
                    if (k.indexOf('cdc_') === 0 || k.indexOf('$cdc_') === 0) {
                      try { delete document[k]; } catch (e) {}
                    }
                  });
                } catch (e) {}
              }
              clean();
              setTimeout(clean, 0);
              setTimeout(clean, 100);
              setInterval(clean, 500);
              document.addEventListener('DOMContentLoaded', clean);
            })();
            """
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": cleanup_js})
            logger.info("干净浏览器模式：跳过 stealth，仅清理 cdc_ 标记")
            return

        candidates = [
            "stealth.min.js",
            os.path.join(os.path.dirname(__file__), "..", "..", "stealth.min.js"),
        ]
        path = next((p for p in candidates if os.path.exists(p)), None)
        if not path:
            logger.warning("旧模式：未找到 stealth.min.js，跳过反检测脚本注入")
            return
        with open(path, mode="r") as f:
            js = f.read()
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": js})
        logger.info("旧模式：已注入 stealth.min.js")
