"""新版 Cap 人机验证（雨云签到页改版后）。

参考 LMTXQ/Rainyun-QingLong 的签到逻辑：

- 签到不再是点「领取奖励」链接后过腾讯滑块，而是
  ``button.daily-check-in-task``（看 ``.badge``）→ 弹窗选「500 积分」→
  过 Cap（``<cap-widget>``，shadow DOM）→ 看 badge/弹窗状态确认。
- Cap 是 PoW 验证：点 shadowRoot 内的 ``.captcha-trigger`` 触发，
  浏览器用 worker 跑 PoW 计算；组件状态在 ``.captcha`` 的 ``data-state``
  上（verifying / done / error）。此处只负责触发，不依赖组件内部
  实现判断成功，成功与否由 :func:`wait_sign_in_result` 按业务状态判定。
- 登录时腾讯滑块和 Cap 两种都可能出现，见 pages.LoginPage。
"""

from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait

if TYPE_CHECKING:  # 仅类型标注，避免循环导入
    from rainyun.browser.session import RuntimeContext

logger = logging.getLogger(__name__)


def _inject_login_hook(driver) -> None:
    """注入网络钩子，记录登录相关接口的响应体，便于定位登录失败原因。

    只在提交登录前注入，只收 login|auth|passport 接口。
    """
    try:
        driver.execute_script(
            "if(window.__rainyunResp) return;"
            "window.__rainyunResp=[];"
            "function rec(url,status,body){"
            "try{if(!/login|auth|passport/i.test(url||''))return;"
            "if(window.__rainyunResp.length>=10)return;"
            "window.__rainyunResp.push({url:String(url).slice(0,120),status:status,"
            "body:String(body||'').slice(0,300)});"
            "}catch(e){}}"
            "var f=window.fetch;"
            "if(f){window.fetch=function(){"
            "var a=arguments;"
            "var u=(typeof a[0]==='string')?a[0]:(a[0]&&a[0].url)||'';"
            "return f.apply(this,a).then(function(r){"
            "try{r.clone().text().then(function(t){rec(u,r.status,t);}).catch(function(){});}catch(e){}"
            "return r;});};}"
            "var op=XMLHttpRequest.prototype.open;"
            "var sd=XMLHttpRequest.prototype.send;"
            "XMLHttpRequest.prototype.open=function(m,u){this.__u=u;return op.apply(this,arguments);};"
            "XMLHttpRequest.prototype.send=function(){"
            "var x=this;"
            "x.addEventListener('load',function(){rec(x.__u,x.status,x.responseText);});"
            "return sd.apply(this,arguments);};"
        )
    except Exception as e:
        logger.warning(f"登录网络钩子注入失败: {e}")


def _login_server_hint(driver) -> str:
    """读取登录接口响应中的错误信息（依赖 _inject_login_hook 注入的钩子）。"""
    try:
        items = driver.execute_script("return window.__rainyunResp || [];") or []
    except Exception:
        return ""

    hints = []
    for item in items:
        body = str(item.get("body") or "").strip()
        try:
            data = json.loads(body)
        except Exception:
            data = None

        if isinstance(data, dict):
            parts = []
            for key in ("code", "msg", "message", "error", "errmsg"):
                if data.get(key) not in (None, ""):
                    parts.append(f"{key}={data[key]}")
            inner = data.get("data")
            if isinstance(inner, dict):
                for key in ("msg", "message", "error"):
                    if inner.get(key):
                        parts.append(f"data.{key}={inner[key]}")
            text = ", ".join(parts) if parts else body[:200]
        else:
            text = body[:200]

        if text:
            hints.append(f"[{item.get('status')}] {text}")

    return " | ".join(dict.fromkeys(hints))


def solve_cap_captcha(ctx: "RuntimeContext") -> bool:
    """处理新版 Cap PoW 人机验证（shadow DOM 组件）。

    要点：
    1. 可点击的是 shadowRoot 内的 .captcha-trigger（role=button），
       外层 .captcha 只是容器；就绪前带 disabled，需等其解除再点。
    2. 不依赖组件内部实现判断成功，改为观察业务状态
       （由 wait_sign_in_result 负责），此处只负责把验证触发出去。
    """
    try:
        logger.info("等待 Cap 人机验证组件加载...")
        ctx.wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "cap-widget")))
        logger.info("检测到 Cap 人机验证组件，准备点击触发")

        # 提升 solver worker 数；不宜占满全部核心，需给 instrumentation 脚本留出 CPU
        worker_count = getattr(ctx.config, "cap_worker_count", 2)
        worker_info = ctx.driver.execute_script(
            "const w=document.querySelector('cap-widget');"
            f"if(w) w.setAttribute('data-cap-worker-count','{worker_count}');"
            "return {cores:(navigator.hardwareConcurrency||0)};"
        ) or {}
        logger.info(
            "求解器配置: CPU核心=%s, worker数=%s",
            worker_info.get("cores"),
            min(worker_info.get("cores") or 8, worker_count),
        )

        def click_trigger(driver):
            """点击 .captcha-trigger；未就绪返回 disabled"""
            return driver.execute_script(
                "const w=document.querySelector('cap-widget');"
                "if(!w||!w.shadowRoot) return 'no-widget';"
                "const t=w.shadowRoot.querySelector('.captcha-trigger');"
                "if(!t) return 'no-trigger';"
                "if(t.hasAttribute('disabled')) return 'disabled';"
                "t.click();"
                "return 'clicked';"
            )

        # 轮询等待触发按钮就绪（最多 10 秒），就绪后点击
        clicked = False
        last_state = None
        deadline = time.time() + 10
        while time.time() < deadline:
            last_state = click_trigger(ctx.driver)
            if last_state == "clicked":
                clicked = True
                break
            if last_state == "no-widget":
                logger.warning("验证组件已消失，跳过点击")
                return True
            time.sleep(0.4)

        if not clicked:
            logger.error(f"无法点击验证按钮（状态: {last_state}）")
            return False

        logger.info("已点击验证按钮，等待求解完成...")

        # 记录 data-state 的每次变化：组件若在 verifying 中途被销毁（gone），
        # 没有状态日志就无法区分是求解成功后被页面移除，还是求解中途失败被移除。
        seen_states: list[str] = []

        def _cap_finished(driver):
            # data-state 设在 .captcha 容器上，取值仅有 verifying / done / error
            st = driver.execute_script(
                "const w=document.querySelector('cap-widget');"
                "if(!w) return 'gone';"
                "if(!w.shadowRoot) return 'pending';"
                "const c=w.shadowRoot.querySelector('.captcha');"
                "if(!c) return 'gone';"
                "const st=c.getAttribute('data-state');"
                "if(st==='done') return 'done';"
                "if(st==='error') return 'error';"
                "return 'pending';"
            )
            if not seen_states or seen_states[-1] != st:
                logger.info(f"Cap 组件状态: {st}")
                seen_states.append(st)
            return st

        def _wait_finished(driver):
            st = _cap_finished(driver)
            return st if st in ("done", "error", "gone") else False

        cap_timeout = getattr(ctx.config, "cap_timeout", 60)
        try:
            state = WebDriverWait(ctx.driver, cap_timeout).until(_wait_finished)
            if state == "error":
                logger.error("人机验证组件返回 error 状态")
                return False
            if state == "gone":
                # 组件销毁可能是成功也可能是失败，交由 token 与业务状态判定
                logger.warning("人机验证组件已销毁，无法从组件状态判断结果")
            else:
                logger.info("✓ 人机验证组件已完成")
        except TimeoutException:
            logger.warning("人机验证组件未报告完成，交由业务状态判定")

        return True
    except Exception as e:
        logger.error(f"人机验证异常: {e}")
        return False


def wait_sign_in_result(ctx: "RuntimeContext") -> bool:
    """等待签到结果。成功信号（任一即可）：
    1. 签到卡片 badge 不再是「去签到」（父组件 refresh 后变为「已完成」）
    2. 签到弹窗标题变为「今日已签到」
    3. 签到弹窗状态文案出现「已领取」"""
    def _snapshot(driver):
        return driver.execute_script(
            "const out={};"
            "const b=document.querySelector('button.daily-check-in-task .badge');"
            "out.badge=b?b.innerText.trim():null;"
            "const t=document.querySelector('.daily-check-in__title');"
            "out.title=t?t.innerText.trim():null;"
            "const s=document.querySelector('.daily-check-in__status');"
            "out.status=s?s.innerText.trim():null;"
            "const ts=[];"
            "document.querySelectorAll('.toast-body,.toast,.alert,.b-toast,.notification,.el-message,.swal2-html-container')"
            ".forEach(function(n){const x=(n.innerText||'').trim();if(x)ts.push(x);});"
            "out.toast=ts.length?ts.join(' | '):null;"
            "return out;"
        ) or {}

    def _done(driver):
        snap = _snapshot(driver)
        badge = snap.get("badge")
        title = snap.get("title") or ""
        status = snap.get("status") or ""
        if badge and badge != "去签到":
            return True
        if "今日已签到" in title:
            return True
        if "已领取" in status:
            return True
        return False

    try:
        # Cap 求解本身可能耗时较久，此处独立放宽到 cap_timeout 秒，避免过早判失败
        cap_timeout = getattr(ctx.config, "cap_timeout", 60)
        WebDriverWait(ctx.driver, cap_timeout).until(_done)
        return True
    except TimeoutException:
        try:
            logger.error(f"签到状态快照: {_snapshot(ctx.driver)}")
        except Exception:
            pass
        return False
