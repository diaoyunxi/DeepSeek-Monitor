#!/usr/bin/env python3
"""
DeepSeek 对话监控与命令执行工具
================================
功能：自动登录 DeepSeek，每 5 秒监控对话列表变化，
当发现新对话且消息以 @ 开头时，执行对应 bash 命令并回复结果。
"""

import argparse
import json
import logging
import os
import re
import shlex
import shutil
import signal

# 仅以参数列表调用固定命令，全部调用点另有 nosec 说明
import subprocess  # nosec B404
import time

from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


# 配置日志
def setup_logging(level_name: str = "INFO"):
    """配置日志系统，支持通过参数设置日志级别。

    Args:
        level_name: 日志级别名称，支持 DEBUG/INFO/WARNING/ERROR/CRITICAL
    """
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler("deepseek_monitor.log", encoding="utf-8"),
        ],
    )


logger = logging.getLogger(__name__)

# DeepSeek 登录页面 URL
LOGIN_URL = "https://chat.deepseek.com/"

# ── 命令白名单（安全策略）──────────────────────────────────────
# 仅允许以下安全命令执行，其他命令一律拒绝，防止远程任意代码执行（CWE-78）
ALLOWED_COMMANDS = frozenset(
    {
        "ls",
        "cat",
        "df",
        "ps",
        "uptime",
        "free",
        "head",
        "tail",
        "grep",
        "wc",
        "date",
        "whoami",
        "id",
        "uname",
        "ifconfig",
        "ip",
        "netstat",
        "ss",
        "top",
        "du",
        "echo",
        "pwd",
        "hostname",
    }
)

# 命令执行改为 subprocess.run(parts, shell=False)：参数永远不会被 shell
# 二次解析，因此不再需要（也不应该使用）一份永远列不全的元字符黑名单。


class DeepSeekMonitor:
    """DeepSeek 对话监控器"""

    def __init__(self, config_path: str = "config.json"):
        """
        初始化监控器

        Args:
            config_path: 配置文件路径，包含 phone、code 和 profile_dir
        """
        self.config = self._load_config(config_path)
        self.driver: webdriver.Chrome | None = None
        self.last_conversations: set = set()  # 上一轮轮询的对话集合（存储url_id）
        self.processed_conversations: set = set()  # 已处理过的对话集合（存储url_id）
        self._processed_order: list = []  # 按处理时间排序的 url_id 列表，用于清理
        self._max_processed: int = 5000  # 最大已处理对话数，防止内存无限增长
        self.is_first_run: bool = True  # 是否首次运行
        self.conversation_titles: dict = {}  # url_id -> title 的映射
        self._message_retry_counts: dict = {}  # url_id -> int: _get_latest_message 返回 None 时的重试计数
        self._send_retry_counts: dict = {}  # url_id -> int: 回复发送失败时的重试计数
        self._pending_retry: set = set()  # url_id: 上一轮获取消息或发送回复失败，下一轮需要重试（不被 last_conversations 吸收）
        # 启动 Chrome 与清理残留进程必须使用同一份归一化路径，否则相对路径
        # 的旧进程不会被匹配到，会继续锁住 profile。
        self.profile_dir = os.path.abspath(self.config.get("profile_dir", "./browser_profile"))
        self._driver_pid = None  # 只终止本 monitor 启动的 chromedriver
        self._first_poll_candidate = None  # 首次运行需稳定列表才能建立基线
        # 安全修复：动态查找 chromedriver，支持配置文件覆盖，避免硬编码路径
        self.chrome_driver_path = (
            self.config.get("chrome_driver_path") or shutil.which("chromedriver") or "/usr/local/bin/chromedriver"
        )
        # 安全修复：授权发送者列表，仅允许指定对话标题触发命令执行 (CWE-862)
        # 空/缺失列表一律拒绝命令执行（fail closed），仅显式列出的标题可执行
        # 字符串写法在 Python 里会被 `title not in "admin"` 当成子串匹配，
        # 任意子串标题都能绕过授权；这里统一规范化，非法类型则 fail-closed。
        senders = self.config.get("authorized_senders", [])
        if isinstance(senders, str):
            senders = [senders]
        elif not isinstance(senders, (list, tuple, set)):
            logger.error("authorized_senders 必须是列表或字符串，当前配置无效，将拒绝所有命令")
            senders = None
        self.authorized_senders: list | None = list(senders) if senders is not None else None

    def _is_authorized(self, conv_title: str) -> bool:
        "校验对话标题是否有权触发命令执行, None 表示配置非法, 拒绝全部"
        if self.authorized_senders is None:
            logger.error("authorized_senders 配置无效，拒绝所有命令执行")
            return False
        if not self.authorized_senders:
            # 缺失或空白名单必须 fail closed：否则任何能制造受监控对话的
            # 第三方都能触发 @ 命令并读回本地文件内容。
            logger.error("authorized_senders 为空，拒绝所有命令执行；请在配置中显式授权对话标题")
            return False
        return conv_title in self.authorized_senders

    def _load_config(self, config_path: str) -> dict:
        """加载配置文件"""
        try:
            with open(config_path, encoding="utf-8") as f:
                config = json.load(f)
            # 验证必需字段：phone 必须存在且为非空字符串
            if "phone" not in config:
                raise ValueError("配置文件中缺少 phone 字段")
            if not config.get("phone"):
                raise ValueError("phone 字段不能为空")
            # 密码登录需要 password，验证码登录需要 code（均须为非空字符串）
            login_type = config.get("login_type", "code")
            if login_type not in ("code", "password"):
                raise ValueError(f"login_type 只能是 'code' 或 'password'，当前值: {login_type!r}")
            if login_type == "password":
                if "password" not in config:
                    raise ValueError("密码登录模式需要 password 字段")
                if not config.get("password"):
                    raise ValueError("password 字段不能为空")
            elif login_type == "code":
                if "code" not in config:
                    raise ValueError("验证码登录模式需要 code 字段")
                if not config.get("code"):
                    raise ValueError("code 字段不能为空")
            logger.info(f"成功加载配置文件: {config_path}")
            return config
        except FileNotFoundError:
            logger.error(f"配置文件不存在: {config_path}")
            raise
        except json.JSONDecodeError as e:
            logger.error(f"配置文件 JSON 解析错误: {e}")
            raise

    def _kill_stale_processes(self):
        """
        杀死所有残留的 Chrome 和 ChromeDriver 进程
        """
        try:
            logger.info("正在清理残留的 Chrome 进程...")
            # 只清理本程序启动的 Chrome（按 --user-data-dir 精确匹配）与名为
            # chromedriver 的进程。原实现 pkill -9 -f "chrome|chromedriver" 的 -f
            # 匹配完整命令行，任何命令行里含 "chrome" 的无关进程（编辑器、CI 任务、
            # 用户自己的浏览器）都会被误杀，模式本身也可能命中调用者。
            profile = os.path.abspath(self.profile_dir or "./browser_profile")
            # 要求 profile 路径之后是空白或命令行结束：无锚定的子串会把
            # "--user-data-dir=/tmp/my_profile_other" 之类无关 Chrome 一起杀掉。
            chrome_pattern = "--user-data-dir=" + re.escape(profile) + r"([[:space:]]|$)"
            # "--" 终止选项解析，避免以 "-" 开头的 pattern 被 pkill 当成选项
            subprocess.run(
                ["pkill", "-9", "-f", "--", chrome_pattern],
                capture_output=True,
                check=False,  # pkill 无匹配进程时返回非零，属正常情况
                # 固定参数列表，不接受外部输入
            )  # nosec B603, B607
            # 只终止本 monitor 启动的 chromedriver，不能用 pkill -x 把同主机上
            # 其它应用的 Selenium 会话一起杀掉；先校验 PID 未被复用。
            pid = self._driver_pid
            if pid:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)  # nosec B603, B607
                else:
                    try:
                        with open(f"/proc/{pid}/cmdline", "rb") as fh:
                            cmdline = fh.read().replace(b"\0", b" ").decode("utf-8", "ignore")
                        if "chromedriver" in cmdline.lower():
                            os.kill(pid, signal.SIGKILL)
                    except (OSError, ProcessLookupError):
                        pass
            logger.info("Chrome 进程清理完成")
        except Exception as e:
            logger.warning(f"清理进程时出错: {e}")

    def _setup_driver(self) -> webdriver.Chrome:
        """
        配置并创建 Chrome 浏览器驱动

        Returns:
            配置好的 Chrome WebDriver 实例
        """
        chrome_options = Options()

        # 无头模式
        chrome_options.add_argument("--headless")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--window-size=1920,1080")

        # 保存浏览器数据目录
        if self.profile_dir:
            chrome_options.add_argument(f"--user-data-dir={self.profile_dir}")

        # 创建 WebDriver 实例，使用已安装的 ChromeDriver
        service = Service(executable_path=self.chrome_driver_path)
        driver = webdriver.Chrome(service=service, options=chrome_options)
        proc = getattr(service, "process", None)
        self._driver_pid = getattr(proc, "pid", None)
        driver.set_page_load_timeout(30)
        driver.implicitly_wait(10)
        return driver

    def login(self) -> bool:
        """
        执行登录流程（手机号 + 验证码）

        Returns:
            登录是否成功
        """
        try:
            # 先清理可能存在的旧进程
            self._kill_stale_processes()

            self.driver = self._setup_driver()
            logger.info("正在打开 DeepSeek 登录页面...")
            self.driver.get(LOGIN_URL)

            # 等待页面加载

            # 检查是否已经登录
            if self._is_logged_in():
                logger.info("检测到已登录状态，跳过登录流程")
                return True

            # 执行登录
            logger.info("检测到需要登录，正在执行登录流程...")
            return self._perform_login()

        except Exception as e:
            logger.error(f"登录过程中发生错误: {e}")
            return False

    def _is_logged_in(self) -> bool:
        """检查是否已登录"""
        try:
            # 如果 URL 包含 sign_in，说明未登录
            if "sign_in" in self.driver.current_url.lower():
                return False
            # 尝试获取页面标题或内容判断
            title = self.driver.title.lower()
            return "deepseek" in title and "log in" not in title
        except Exception:
            return False

    def _perform_login(self) -> bool:
        """
        执行登录操作（支持密码登录和验证码登录）

        Returns:
            登录是否成功
        """
        try:
            phone = self.config["phone"]
            login_type = self.config.get("login_type", "code")  # "password" 或 "code"

            # 等待登录表单加载
            WebDriverWait(self.driver, 15).until(EC.presence_of_element_located((By.TAG_NAME, "input")))

            # 如果是密码登录，先点击"密码登录"按钮
            if login_type == "password":
                self._click_password_login()

            # 获取所有输入框
            inputs = self.driver.find_elements(By.TAG_NAME, "input")

            # 填写手机号
            if len(inputs) >= 1:
                inputs[0].clear()
                inputs[0].send_keys(phone)

            # 根据登录方式填写密码或验证码
            if login_type == "password":
                password = self.config.get("password", "")
                if len(inputs) >= 2:
                    inputs[1].clear()
                    inputs[1].send_keys(password)
            else:
                code = self.config.get("code", "")
                if len(inputs) >= 2:
                    inputs[1].clear()
                    inputs[1].send_keys(code)

            # 查找并点击登录按钮
            self._click_login_button()

            # 等待登录完成
            WebDriverWait(self.driver, 30).until(lambda d: "sign_in" not in d.current_url.lower())

            # 额外等待页面加载

            logger.info("登录成功！")
            return True

        except TimeoutException:
            logger.error("登录超时，请检查账号信息是否正确")
            return False
        except NoSuchElementException as e:
            logger.error(f"找不到登录元素: {e}")
            return False
        except Exception as e:
            logger.error(f"登录过程中发生未知错误: {e}")
            return False

    def _click_password_login(self) -> bool:
        """点击密码登录按钮"""
        try:
            # 查找"密码登录"或"Login with password"按钮
            selectors = [
                (By.XPATH, "//div[contains(@class, 'ds-button')]//span[contains(text(), '密码登录')]"),
                (By.XPATH, "//div[contains(@class, 'ds-button')]//span[contains(text(), 'Login with password')]"),
                (
                    By.XPATH,
                    "//div[contains(@class, 'ds-sign-in-form__social-link')]//span[contains(text(), '密码登录')]",
                ),
                (
                    By.XPATH,
                    "//div[contains(@class, 'ds-sign-in-form__social-link')]"
                    "//span[contains(text(), 'Login with password')]",
                ),
            ]

            for selector in selectors:
                try:
                    elements = self.driver.find_elements(selector[0], selector[1])
                    for elem in elements:
                        if elem.is_displayed():
                            elem.click()

                            return True
                except Exception as e:
                    logger.debug(f"跳过元素: {e}", exc_info=True)
                    continue

            # 备用方案：查找包含"password"或"密码"的元素
            all_elements = self.driver.find_elements(By.TAG_NAME, "*")
            for elem in all_elements:
                text = elem.text.lower()
                if "password" in text or "密码" in text:
                    try:
                        # 尝试点击父元素或祖父元素
                        # 注意：Selenium WebElement 没有 .parent 属性，
                        # 必须使用 XPath "./.." 获取父元素
                        current = elem
                        for _ in range(3):
                            current = current.find_element(By.XPATH, "./..")
                            if current and current.is_displayed():
                                current.click()

                                return True
                    except Exception as e:
                        logger.debug(f"跳过元素: {e}", exc_info=True)
                        continue

            logger.warning("未找到密码登录按钮")
            return False

        except Exception as e:
            logger.error(f"点击密码登录按钮时出错: {e}")
            return False

    def _click_login_button(self) -> bool:
        """点击登录按钮"""
        try:
            # 尝试多种选择器
            selectors = [
                (By.XPATH, "//div[@role='button' and contains(text(), 'Log in')]"),
                (By.XPATH, "//div[@role='button' and contains(text(), 'Log in')]"),
                (By.XPATH, "//div[@role='button' and contains(text(), '登录')]"),
                (By.CSS_SELECTOR, ".ds-button[role='button']"),
            ]

            for selector in selectors:
                try:
                    elements = self.driver.find_elements(selector[0], selector[1])
                    for elem in elements:
                        if elem.is_displayed() and elem.is_enabled():
                            text = elem.text.strip()
                            if "log in" in text.lower() or "登录" in text:
                                elem.click()
                                return True
                except Exception as e:
                    logger.debug(f"跳过元素: {e}", exc_info=True)
                    continue

            # 备用：点击最后一个可见的按钮
            buttons = self.driver.find_elements(By.CSS_SELECTOR, "[role='button']")
            for btn in reversed(buttons):
                if btn.is_displayed() and btn.is_enabled():
                    btn.click()
                    return True

            logger.warning("未找到登录按钮")
            return False

        except Exception as e:
            logger.error(f"点击登录按钮时出错: {e}")
            return False

    def _get_conversations(self) -> list:
        """
        获取当前对话列表

        Returns:
            [(标题, url_id)] 列表
        """
        conversations = []
        try:
            # 等待页面完全加载

            # 获取页面源代码，使用更精确的选择器
            # 对话链接：class="_546d736" 且包含 href="/a/chat/s/"
            conversation_links = self.driver.find_elements(By.CSS_SELECTOR, "a[href*='/a/chat/s/']")

            if conversation_links:
                for link in conversation_links:
                    try:
                        # 多策略提取对话标题，避免依赖单一 class 名
                        title = None

                        # 策略1: 尝试多个可能的 class 名（DeepSeek 可能更新 DOM）
                        possible_classes = ["c08e6e93", "_546d736", "conversation-title"]
                        for cls in possible_classes:
                            try:
                                title_elem = link.find_element(By.CSS_SELECTOR, f"div.{cls}")
                                candidate = title_elem.text.strip()
                                if candidate:
                                    title = candidate
                                    break
                            except NoSuchElementException:
                                continue

                        # 策略2: 获取 link 下的第一个 div 的文本
                        if not title:
                            try:
                                divs = link.find_elements(By.TAG_NAME, "div")
                                for div in divs:
                                    candidate = div.text.strip()
                                    if candidate and len(candidate) > 0 and len(candidate) < 200:
                                        title = candidate
                                        break
                            except Exception as exc:
                                logger.debug("策略2 提取标题候选失败: %s", exc)

                        # 策略3: 直接使用 link 的文本内容
                        if not title:
                            title = link.text.strip()

                        # 提取URL中的对话ID
                        href = link.get_attribute("href")
                        url_id = href.split("/")[-1] if href else ""

                        # 如果 url_id 提取失败，生成唯一 ID 而非使用标题（防止同名对话碰撞）
                        if not url_id:
                            import hashlib

                            digest = hashlib.md5(
                                (title + str(len(conversations))).encode(), usedforsecurity=False
                            ).hexdigest()
                            url_id = f"title_{digest[:12]}"
                            logger.debug(f"URL ID 提取失败，生成备用 ID: {url_id} (标题: {title})")

                        if title and len(title) > 0:
                            conversations.append((title, url_id))
                            # 更新标题映射
                            self.conversation_titles[url_id] = title
                    except Exception as exc:
                        # 如果找不到标题元素，跳过
                        logger.debug("获取标题元素失败: %s", exc)
                        continue
            else:
                # 备用方案：从页面文本中提取
                body_text = self.driver.find_element(By.TAG_NAME, "body").text

                if body_text:
                    # 按行分割
                    lines = body_text.split("\n")

                    # 过滤出有效的对话标题
                    exclude_words = [
                        "发送",
                        "登录",
                        "密码",
                        "验证码",
                        "Terms",
                        "Privacy",
                        "New chat",
                        "Start chatting",
                        "Instant",
                        "Expert",
                        "Vision",
                        "DeepThink",
                        "Search",
                        "AI-generated",
                        "for reference only",
                        "Continue",
                        "Contact us",
                        "Today",
                        "Yesterday",
                        "7 Days",
                        "30 Days",
                        "14 Days",
                        "21 Days",
                        "Last 7 days",
                        "Last 30 days",
                    ]

                    # 过滤年份开头的内容（如 "2026-07", "2026-06"）
                    year_pattern = re.compile(r"^\d{4}[-/]\d{2}")

                    for raw_line in lines:
                        line = raw_line.strip()
                        # 过滤条件
                        if not line:
                            continue
                        if len(line) < 2 or len(line) > 100:
                            continue
                        if any(word in line for word in exclude_words):
                            continue
                        # 排除明显的非对话内容
                        if line.startswith("@") or line.startswith("#"):
                            continue
                        if "http" in line.lower():
                            continue
                        # 排除年份标签
                        if year_pattern.match(line):
                            continue

                        # 备用方案：生成唯一 ID 防止同名碰撞
                        import hashlib

                        digest = hashlib.md5(
                            (line + str(len(conversations))).encode(), usedforsecurity=False
                        ).hexdigest()
                        fallback_id = f"body_{digest[:12]}"
                        conversations.append((line, fallback_id))

            return conversations

        except Exception as e:
            logger.warning(f"获取对话列表时出错: {e}")
            return conversations

    def _click_conversation(self, title: str) -> bool:
        """
        点击指定对话

        Args:
            title: 对话标题

        Returns:
            点击是否成功
        """
        try:
            # 等待页面稳定

            # 查找所有可点击元素
            clickables = self.driver.find_elements(By.CSS_SELECTOR, '[role="button"], button, a, [class*="item"], li')

            for elem in clickables:
                try:
                    elem_text = elem.text.strip()
                    if elem_text == title:
                        elem.click()
                        logger.info(f"已点击对话: {title}")
                        # 等待页面加载

                        return True
                except (NoSuchElementException, StaleElementReferenceException):
                    continue

            logger.warning(f"未找到对话: {title}")
            return False

        except Exception as e:
            logger.error(f"点击对话时出错: {e}")
            return False

    def _get_latest_message(self, fallback_title: str = "") -> str | None:
        """
        获取当前对话最后一条 @ 命令

        策略优先级：
        1. 定位对话气泡容器（按从后往前顺序），取容器完整 textContent 校验
        2. TreeWalker 遍历文本节点（兼容边界情况）
        3. 回退到对话标题

        Args:
            fallback_title: 当 DOM 解析失败时的回退标题

        Returns:
            以 @ 开头的命令消息；返回空字符串表示不含 @ 命令；
            返回 None 表示发生异常需重试
        """
        try:
            WebDriverWait(self.driver, 10).until(EC.presence_of_element_located((By.TAG_NAME, "body")))
            import time

            time.sleep(0.5)

            message = self.driver.execute_script("""
                // ---- 校验：文本是否为一条完整的 @ 命令 ----
                function isValidCommand(text) {
                    if (!text || !text.trim().startsWith('@')) return false;
                    var t = text.trim();
                    var afterAt = t.slice(1).trim();
                    if (afterAt.length === 0 || afterAt.length >= 200) return false;
                    if (/^(?:帮我|请|需要|可以|怎么|如何|为什么)/.test(afterAt) ||
                        /^(?:怎样|介绍|说明|解释|显示|列出|查看)/.test(afterAt) ||
                        /^(?:运行|执行|打开|创建|新建|生成|输出)/.test(afterAt) ||
                        /^(?:返回|使用|调用|方法|格式|写法|示例)/.test(afterAt) ||
                        /^例子/.test(afterAt)) return false;
                    if (/^[\u4e00-\u9fa5]/.test(afterAt)) return false;
                    if (/^<system/i.test(t)) return false;
                    return true;
                }

                var mainContent = document.querySelector('main') ||
                                  document.querySelector('[role="main"]') ||
                                  document.querySelector('.main') ||
                                  document.body;

                // ---- 策略 1：定位消息气泡容器，从后往前取完整文本 ----
                // 关键：一个消息气泡可能包含多个子元素（<pre><code>等），
                // 必须取整个容器的 textContent，不能只取单个文本节点。
                var bubbles = mainContent.querySelectorAll(
                    '[class*="message"], [class*="bubble"], [class*="chat-item"], [class*="msg-"]'
                );
                for (var i = bubbles.length - 1; i >= 0; i--) {
                    var bubble = bubbles[i];
                    // 跳过 assistant / AI 回复容器
                    var cls = (bubble.className || '').toLowerCase();
                    if (cls.indexOf('assistant') !== -1 || cls.indexOf('ai ') !== -1 ||
                        cls.indexOf('ai-message') !== -1 || cls.indexOf('ai_response') !== -1) {
                        continue;
                    }
                    var bubbleText = bubble.textContent.trim();
                    if (isValidCommand(bubbleText)) {
                        return bubbleText;
                    }
                }

                // ---- 策略 2：反向扫描所有块级/内联元素，取完整文本 ----
                var allEls = mainContent.querySelectorAll('*');
                for (var j = allEls.length - 1; j >= 0; j--) {
                    var el = allEls[j];
                    var elText = el.textContent.trim();
                    if (isValidCommand(elText)) {
                        return elText;
                    }
                }

                return null;
            """)

            if message:
                message = " ".join(message.split())
                logger.info(f"获取到命令消息（长度: {len(message)}）: {message[:80]}")
                return message

            if fallback_title and fallback_title.startswith("@"):
                logger.info(f"DOM 未找到命令消息，使用对话标题作为回退: {fallback_title}")
                return fallback_title

            return ""

        except Exception as e:
            logger.warning(f"获取消息时出错: {e}")
            return None

    def _validate_command(self, command: str) -> tuple:
        """校验命令是否只由白名单可执行文件 + 普通参数组成。

        命令来自 DeepSeek 对话消息（远程内容）。校验直接针对 shlex 解析出的
        token 列表，实际执行也用同一份列表且 shell=False，因此参数中的
        `; | $() `` 等字符只是字面字符串，不再具备执行能力，无需黑名单。
        Returns: (is_valid, reason)
        """
        if not command or not command.strip():
            return False, "命令为空"
        cmd_stripped = command.strip()
        if len(cmd_stripped) > 1024:
            return False, f"命令过长（{len(cmd_stripped)} 字符），最大 1024"
        try:
            parts = shlex.split(cmd_stripped)
        except ValueError as e:
            return False, f"命令解析失败: {e}"
        if not parts:
            return False, "命令为空"
        base_cmd = parts[0]
        # 不允许路径形式（./ls、/bin/ls、/tmp/x/ls）：shell=False 下这会直接
        # 执行该文件，绕过「只跑 PATH 中白名单命令」的约束。
        if base_cmd not in ALLOWED_COMMANDS:
            return False, f"命令 '{base_cmd}' 不在白名单中。允许: {', '.join(sorted(ALLOWED_COMMANDS))}"
        return True, ""

    def _execute_bash_command(self, command: str) -> tuple:
        """
        执行已通过校验的命令（不经 shell）

        Args:
            command: 要执行的命令（来自远端对话消息）

        Returns:
            (stdout, stderr, returncode) 元组
        """
        # 安全校验：白名单可执行文件 + shlex token 直传
        is_valid, reason = self._validate_command(command)
        if not is_valid:
            logger.warning(f"命令被拒绝: {reason} | 原始命令: {command[:80]}")
            return "", f"命令被拒绝: {reason}", 1

        logger.info(f"执行命令: {command}")
        try:
            # 与 _validate_command 使用同一份 shlex 解析结果，且明确 shell=False。
            # 原实现把「原始字符串」交给 bash -c 再解析一次，校验对象与实际
            # 执行对象不一致（CWE-78 类脆弱面）：只能靠一份永远列不全的元字符
            # 黑名单兜底，还会误拒 echo "a;b" 这类合法命令。
            parts = shlex.split(command.strip())
            result = subprocess.run(
                parts,
                check=False,
                capture_output=True,
                text=True,
                timeout=60,  # 60秒超时
                # 命令已由 _validate_command 白名单校验并用 shlex 解析
                shell=False,  # nosec B603
            )
            # 截断超长输出防止 WebSocket 发送失败和内存压力 (CWE-770)
            MAX_OUTPUT_LENGTH = 50000
            stdout = result.stdout[:MAX_OUTPUT_LENGTH] if result.stdout else ""
            stderr = result.stderr[:MAX_OUTPUT_LENGTH] if result.stderr else ""
            if result.stdout and len(result.stdout) > MAX_OUTPUT_LENGTH:
                stdout += f"\n... [输出已截断，总长度: {len(result.stdout)}]"
            return stdout, stderr, result.returncode
        except subprocess.TimeoutExpired:
            logger.error(f"命令执行超时: {command}")
            return "", "命令执行超时", 1
        except Exception as e:
            logger.error(f"命令执行出错: {e}")
            return "", "命令执行出错", 1

    def _send_response(self, response_text: str) -> bool:
        """
        发送回复消息 - 使用多策略确保发送成功

        Args:
            response_text: 回复内容

        Returns:
            发送是否成功
        """
        try:
            import time

            from selenium.webdriver.common.action_chains import ActionChains

            # 记录发送前的URL，用于检测页面跳转
            url_before = self.driver.current_url
            logger.info(f"发送前URL: {url_before}")

            # 等待输入框加载并可见
            input_box = WebDriverWait(self.driver, 10).until(
                EC.visibility_of_element_located((By.CSS_SELECTOR, "textarea[name='search']"))
            )
            logger.info("找到输入框: textarea[name='search']")

            # 使用 JavaScript 设置 textarea 值，避免 send_keys 逐字符输入时
            # Vue.js 响应式系统在高输入速率下丢失字符的问题。
            # 通过 JS 设置 value 后触发 input + change 事件，确保 Vue 双向绑定正确更新。
            # 注意：必须使用 Object.getOwnPropertyDescriptor 获取原生 setter，
            # 否则 Vue 的自定义 setter 可能拦截不到值变更。
            response_text = response_text.replace("\r\n", "\n").replace("\r", "\n")
            self.driver.execute_script(
                """
                const textarea = arguments[0];
                const text = arguments[1];
                const nativeSetter = Object.getOwnPropertyDescriptor(
                    window.HTMLTextAreaElement.prototype, 'value').set;
                nativeSetter.call(textarea, text);
                textarea.dispatchEvent(new Event('input', { bubbles: true }));
                textarea.dispatchEvent(new Event('change', { bubbles: true }));
            """,
                input_box,
                response_text,
            )
            logger.info(f"文本已通过 JavaScript 设置（{len(response_text)} 字符）: {response_text[:30]!r}...")

            time.sleep(0.5)

            # 多策略发送消息
            sent = False

            # 策略1: 使用键盘Enter发送（首选，最直接）
            if not sent:
                try:
                    logger.info("策略1: 使用键盘Enter发送")
                    actions = ActionChains(self.driver)
                    actions.click(input_box)
                    actions.send_keys(Keys.ENTER)
                    actions.perform()
                    # 等待页面更新
                    time.sleep(2)
                    # 验证发送成功
                    if self._verify_send_success(response_text, url_before):
                        sent = True
                        logger.info("策略1成功")
                except Exception as e:
                    logger.error(f"策略1失败: {e}")

            # 策略2: 使用JavaScript触发keydown事件（备用）
            if not sent:
                try:
                    logger.info("策略2: 使用JavaScript触发Enter事件")
                    result = self.driver.execute_script("""
                        const textarea = document.querySelector('textarea[name="search"]');
                        if (textarea) {
                            textarea.dispatchEvent(new KeyboardEvent('keydown', {
                                key: 'Enter',
                                code: 'Enter',
                                keyCode: 13,
                                bubbles: true
                            }));
                            return 'triggered_enter_event';
                        }
                        return 'not found';
                    """)
                    logger.info(f"策略2 JS结果: {result}")
                    time.sleep(2)
                    if self._verify_send_success(response_text, url_before):
                        sent = True
                        logger.info("策略2成功")
                except Exception as e:
                    logger.error(f"策略2失败: {e}")

            if sent:
                logger.info("已发送回复")
                return True
            logger.error("所有发送策略均失败")
            return False

        except Exception as e:
            logger.error(f"发送回复时出错: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return False

    def _verify_send_success(self, expected_text, url_before=None, timeout=5.0):
        """验证消息是否真正发送成功

        验证条件（必须同时满足）：
        1. 输入框已清空
        2. 消息文本出现在页面中（或URL已跳转到新对话）

        注意：仅检查输入框清空不够，因为点击disabled按钮也会清空输入框

        Args:
            expected_text: 期望发送的文本
            url_before: 发送前的URL（用于检测跳转）
            timeout: 最大等待时间（秒），默认为5秒

        Returns:
            验证是否成功
        """

        start_time = time.time()
        check_interval = 0.3

        while time.time() - start_time < timeout:
            try:
                # 检查输入框是否为空
                current_input = self.driver.find_element(By.CSS_SELECTOR, "textarea[name='search']")
                current_value = current_input.get_attribute("value")
                input_empty = not current_value or current_value.strip() == ""

                # 检查URL是否变化（新建对话）
                url_changed = False
                if url_before:
                    current_url = self.driver.current_url
                    url_changed = url_before != current_url and "/a/chat/s/" in current_url

                # 检查文本是否出现在页面中
                # 注意：多行消息在页面渲染后，空白（换行/空格）格式可能与原文不同
                # 使用规范化空白（合并连续空白为单空格）而非去除全部空白，
                # 避免 "helloworld" 误匹配 "hello world" 等假阳性
                body_text = self.driver.find_element(By.TAG_NAME, "body").text
                normalized_expected = " ".join(expected_text.split())
                normalized_body = " ".join(body_text.split())
                text_in_page = normalized_expected in normalized_body

                # 验证成功条件：输入框清空 AND (文本在页面中 OR URL已变化)
                if input_empty and (text_in_page or url_changed):
                    logger.info("验证通过: 消息已发送成功")
                    return True

            except Exception:
                logger.debug("验证轮询中发生异常", exc_info=True)
            time.sleep(check_interval)

        logger.warning(f"验证失败: 在{timeout}秒内未检测到发送成功的证据")
        return False

    def run(self):
        """
        运行监控主循环（持续刷新模式）
        """
        logger.info("开始 DeepSeek 监控...")

        # 登录
        if not self.login():
            logger.error("登录失败，退出程序")
            return

        logger.info("监控已启动，持续刷新页面检查新对话...")

        reconnect_count = 0
        max_reconnect = 5

        try:
            _max_iter = 1000000  # Safety limit
            while True:
                # 本轮未被处理的新对话 ID；末尾更新 last_conversations 时必须
                # 把它们排除，否则下一轮 new_url_ids 为空，这些命令永不执行。
                unhandled_new_ids: set[str] = set()
                try:
                    # 刷新页面获取最新对话列表
                    logger.info("刷新页面...")
                    self.driver.refresh()

                    # 获取当前对话列表
                    current_conversations = self._get_conversations()

                    if self.is_first_run:
                        # 首次运行：必须拿到完整且稳定的列表才能建立基线。
                        # 空列表或仍在不完整抓取中若直接标记完成，稍后出现的
                        # 历史对话会被当成新对话，@ 命令被重新执行并再次回复。
                        ids = {url_id for _, url_id in current_conversations}
                        if not ids:
                            logger.warning("首次运行未获得对话列表，等待完整列表后再建立基线")
                        elif self._first_poll_candidate == ids:
                            logger.info(f"首次运行，缓存 {len(ids)} 个现有对话")
                            self.last_conversations = set(ids)
                            # 统一走有界 helper，processed_conversations 与
                            # _processed_order 都受 _max_processed 约束。
                            for url_id in ids:
                                self._mark_processed(url_id)
                            self.is_first_run = False
                            self._first_poll_candidate = None
                        else:
                            logger.info("首次运行：等待对话列表稳定以确认完整性")
                            self._first_poll_candidate = ids
                    else:
                        # 后续运行：只处理新增的对话（基于URL ID）
                        current_url_ids = {url_id for _, url_id in current_conversations}
                        new_url_ids = current_url_ids - self.last_conversations - self.processed_conversations
                        # 上一轮获取消息失败的对话仍需重试：即便它已被 last_conversations
                        # 视为「已知」，也应在下一轮重新取消息，直到成功或达到重试上限。
                        new_url_ids = (new_url_ids | self._pending_retry) & current_url_ids

                        if new_url_ids:
                            # 找到新对话的标题
                            new_conversations = [
                                (title, url_id) for title, url_id in current_conversations if url_id in new_url_ids
                            ]
                            logger.info(f"发现 {len(new_conversations)} 个新对话")

                            for conv_title, conv_url_id in new_conversations[:3]:  # 限制处理最多3个新对话
                                # 点击新对话
                                if self._click_conversation(conv_title):
                                    # 获取最新消息（传入标题作为回退）
                                    message = self._get_latest_message(fallback_title=conv_title)

                                    if message and message.startswith("@"):
                                        # 安全修复：校验发送者是否在授权列表中 (CWE-862)
                                        if not self._is_authorized(conv_title):
                                            logger.warning(
                                                f"未授权的发送者 '{conv_title}' 尝试执行命令，已拒绝。"
                                                f"授权列表: {self.authorized_senders}"
                                            )
                                            self._mark_processed(conv_url_id)
                                            continue

                                        # 提取命令
                                        command = message[1:].strip()  # 去掉 @ 符号
                                        logger.info(f"检测到 @ 命令: {command}")

                                        # 执行命令
                                        stdout, stderr, returncode = self._execute_bash_command(command)
                                        logger.info(f"命令执行完成，返回码: {returncode}")

                                        # 构造回复内容（不带前缀，保留换行）
                                        # 命令执行完成但没有任何输出时，统一回复 no output
                                        stdout_text = (stdout or "").strip()
                                        stderr_text = (stderr or "").strip()

                                        if returncode == 0:
                                            # 执行成功：优先回复 stdout；
                                            # stdout 为空时回退到 stderr（部分命令把信息输出到 stderr）；
                                            # 两者都为空则回复 no output
                                            if stdout_text:
                                                response = stdout_text
                                            elif stderr_text:
                                                response = stderr_text
                                            else:
                                                response = "no output"
                                        else:
                                            # 执行失败：回复 stderr；
                                            # 无错误输出时回复“执行失败: no output”，保留失败状态说明
                                            response = f"执行失败: {stderr_text if stderr_text else 'no output'}"
                                        logger.info(
                                            f"执行结果预览: {response[:100]}{'...' if len(response) > 100 else ''}"
                                        )

                                        # 发送回复
                                        send_result = self._send_response(response)
                                        logger.info(f"发送回复完成: {'成功' if send_result else '失败'}")

                                        if not send_result:
                                            # 命令已执行但回复发送失败：不能标记已处理，
                                            # 否则命令结果永远不会送达，也不会被重试。
                                            # 累计失败次数，达到上限后放弃，避免每轮无限重试。
                                            failures = self._send_retry_counts.get(conv_url_id, 0) + 1
                                            self._send_retry_counts[conv_url_id] = failures
                                            max_send_retries = 3
                                            if failures >= max_send_retries:
                                                logger.error(
                                                    f"对话 '{conv_title}' 回复连续发送失败 {failures} 次，放弃重试"
                                                )
                                                self._mark_processed(conv_url_id)
                                            else:
                                                logger.warning(
                                                    f"对话 '{conv_title}' 回复发送失败"
                                                    f"（第 {failures}/{max_send_retries} 次），下一轮重试"
                                                )
                                                self._pending_retry.add(conv_url_id)
                                            continue

                                        # 等待2秒，确保回复已提交
                                        import time

                                        time.sleep(2)
                                        logger.info(f"已处理并回复对话: {conv_title}")
                                    elif message is None:
                                        # 获取消息时发生异常，累计重试次数；超过上限则标记为已处理，防止无限重试风暴
                                        retry_count = self._message_retry_counts.get(conv_url_id, 0) + 1
                                        self._message_retry_counts[conv_url_id] = retry_count
                                        max_retries = 3
                                        if retry_count >= max_retries:
                                            logger.error(
                                                f"对话 '{conv_title}' 获取消息连续失败 {retry_count} 次，"
                                                f"标记为已处理以终止重试风暴"
                                            )
                                            self._mark_processed(conv_url_id)
                                            self._message_retry_counts.pop(conv_url_id, None)
                                            self._pending_retry.discard(conv_url_id)
                                        else:
                                            logger.warning(
                                                f"对话 '{conv_title}' 获取消息异常"
                                                f"（第 {retry_count}/{max_retries} 次），本轮跳过"
                                            )
                                            # 标记为待重试：下一轮即使 last_conversations 已含它也会被重新处理
                                            self._pending_retry.add(conv_url_id)
                                        continue
                                    else:
                                        # 返回空字符串表示已确认该对话不含 @ 命令
                                        logger.info(f"对话 '{conv_title}' 不含 @ 命令，跳过")

                                    # 处理完标记为已处理，避免重复检查（使用URL ID）
                                    self._mark_processed(conv_url_id)
                                    logger.info(f"已标记对话为已处理: {conv_title} (ID: {conv_url_id})")
                        else:
                            logger.info("未检测到新对话")

                        # 只处理前 3 个新对话/点击失败的都算未处理
                        unhandled_new_ids = new_url_ids - self.processed_conversations
                        if unhandled_new_ids:
                            logger.info("本轮仍有 %d 个新对话待下一轮处理", len(unhandled_new_ids))

                    # 更新上一轮对话列表（存储 URL ID）
                    current_url_ids = {url_id for _, url_id in current_conversations}
                    if current_url_ids:
                        self.last_conversations = current_url_ids - unhandled_new_ids
                    else:
                        # 页面刷新抖动/选择器失效时可能返回空列表：保留上一轮快照与
                        # 已处理记录，否则下一轮所有历史对话都会被当成「新对话」，
                        # 其中的 @ 命令会被重新执行并再次回复（命令重放）。
                        logger.warning("本轮未获取到对话列表，保留上一轮状态，跳过状态更新")
                    # 不再用 processed_conversations &= current_url_ids 按当前列表裁剪：
                    # 列表短暂缺失或只取到部分条目时会清空已处理记录，导致历史命令重放。
                    # 内存增长由 _mark_processed() 的 _max_processed 上限淘汰控制。
                    reconnect_count = 0  # 重置重连计数

                except Exception as e:
                    # 处理浏览器会话失效等错误
                    error_msg = str(e)
                    if (
                        "invalid session id" in error_msg
                        or "session deleted" in error_msg
                        or "session not created" in error_msg
                    ):
                        logger.warning(f"浏览器会话失效，尝试重新登录... ({reconnect_count + 1}/{max_reconnect})")
                        reconnect_count += 1
                        if reconnect_count >= max_reconnect:
                            logger.error("重连次数过多，退出程序")
                            break
                        try:
                            if self.driver:
                                try:
                                    self.driver.quit()
                                except Exception as quit_err:
                                    logger.debug(f"driver.quit() 失败（可忽略）: {quit_err}")
                            # 清理残留进程
                            self._kill_stale_processes()

                            if self.login():
                                logger.info("重新登录成功")
                                reconnect_count = 0
                        except Exception as reconnect_err:
                            logger.error(f"重新登录失败: {reconnect_err}")
                    else:
                        logger.warning(f"监控过程中出错: {e}")

                # 短暂等待后继续
                import time

                time.sleep(5)  # 每5秒检查一次，避免频繁刷新页面

        except KeyboardInterrupt:
            logger.info("收到中断信号，正在关闭...")
        except Exception as e:
            logger.error(f"监控过程中发生错误: {e}")
        finally:
            self.shutdown()

    def _mark_processed(self, url_id: str) -> None:
        """将对话标记为已处理，并在超出上限时淘汰最早记录"""
        self._pending_retry.discard(url_id)  # 已成功处理，不再需要重试
        self._send_retry_counts.pop(url_id, None)
        if url_id not in self.processed_conversations:
            self.processed_conversations.add(url_id)
            self._processed_order.append(url_id)
        # 两个结构都受 _max_processed 约束：set 不会无限增长，order 也不会
        # 因重复标记而积累历史条目。
        while len(self._processed_order) > self._max_processed:
            oldest = self._processed_order.pop(0)
            self.processed_conversations.discard(oldest)

    def shutdown(self):
        """关闭浏览器并清理资源（防御式：driver.quit() 失败时强制杀进程）"""
        if self.driver:
            logger.info("正在关闭浏览器...")
            try:
                self.driver.quit()
                logger.info("浏览器已关闭")
            except Exception as e:
                logger.warning(f"driver.quit() 失败，将强制清理进程: {e}")
        # 无论 quit 是否成功，都清理残留 Chrome 进程
        self._kill_stale_processes()


def _graceful_shutdown(signum, frame):
    """优雅关闭：清理浏览器资源后退出"""
    logger.info("Received shutdown signal, cleaning up...")
    import sys

    sys.exit(0)


signal.signal(signal.SIGTERM, _graceful_shutdown)
signal.signal(signal.SIGINT, _graceful_shutdown)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DeepSeek 对话监控工具")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="日志级别 (默认: INFO)",
    )
    args = parser.parse_args()
    setup_logging(args.log_level)
    monitor = DeepSeekMonitor()
    monitor.run()
