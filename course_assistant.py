"""智慧树视频辅助播放。页面 JavaScript 仅用于读取状态。"""
import argparse
import hashlib
import json
import logging
import os
import random
import re
import time
import threading
from dataclasses import dataclass, fields
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout, sync_playwright

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("course_assistant")
PLAYBACK_RATE = 1.5


class NeedsUser(RuntimeError):
    pass


class RetryableTimeout(NeedsUser):
    pass


class RetryableDialogs(NeedsUser):
    pass


@dataclass
class Config:
    probe_seconds: float = 2.0
    stall_seconds: float = 30.0
    action_timeout_ms: int = 5000
    navigation_timeout_ms: int = 15000
    poll_seconds: float = 1.0
    max_resume_attempts: int = 2
    allowed_hosts: tuple = ("studyh5.zhihuishu.com", "studyvideoh5.zhihuishu.com",
                            "studyservice.zhihuishu.com", "wisdom-mooc.zhihuishu.com")
    frame_selector: str = ""
    video_selector: str = "video#vjs_container_html5_api, #container video"
    play_selector: str = ("#vjs_container .vjs-play-control, #vjs_container .vjs-big-play-button, "
                          ".controlsBar #playButton, .controlsBar .playButton, .controlsBar .play, "
                          ".videoArea .playButton, #container .bigPlayButton")
    dialog_selector: str = '[role="dialog"], .el-dialog, .ant-modal, .van-popup'
    option_selector: str = ('.el-radio, [role="radio"], label:has(input[type="radio"]), '
                            '.ques-list .item > .option')
    question_selector: str = '.ques-list .item .question-info, .question-text, .question-content, .question-stem'
    selected_option_selector: str = 'input:checked, [aria-checked="true"], .is-checked, .class-question-select.isSelect'
    feedback_selector: str = ".answer-result, .result, .feedback, #feedback, .correct-ops, .dialog-footer .btn.is-finish"
    close_selector: str = ('.el-dialog__headerbtn, [aria-label="关闭"], [aria-label="Close"], '
                           '.ai-class-exercise-dialog-header .header-icon')
    item_selector: str = ".chapter-content-second, .chapter-item:not(:has(.chapter-content-second)) > .item-box"
    current_selector: str = (".chapter-content-second.current, "
                             ".chapter-item.current:not(:has(.chapter-content-second)) > .item-box")
    chapter_selector: str = ".el-collapse-item, .chapter-item:not(.el-collapse-item .chapter-item)"
    chapter_header_selector: str = '[id^="el-collapse-head-"]'

    def __post_init__(self):
        for key in ("probe_seconds", "stall_seconds", "poll_seconds", "action_timeout_ms",
                    "navigation_timeout_ms"):
            if not isinstance(getattr(self, key), (int, float)) or getattr(self, key) <= 0:
                raise ValueError(f"{key} 必须大于 0")
        if not 1 <= self.max_resume_attempts <= 3:
            raise ValueError("max_resume_attempts 必须在 1 至 3 之间")
        if not self.allowed_hosts or any(not isinstance(h, str) or
                not re.fullmatch(r"[a-z0-9-]+\.zhihuishu\.com", h) for h in self.allowed_hosts):
            raise ValueError("allowed_hosts 只能列出明确的 zhihuishu.com 子域名")

    @classmethod
    def load(cls, path):
        if path is None:
            return cls()
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        unknown = set(data) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError("配置含未知字段：" + ", ".join(sorted(unknown)))
        return cls(**data)


def allowed_url(url, config):
    try:
        u = urlsplit(url)
        return (u.scheme == "https" and u.hostname in config.allowed_hosts
                and u.port in (None, 443) and not u.username and not u.password)
    except ValueError:
        return False


def assessment_path(url):
    return bool(re.search(r"/(?:exam|test|examination)(?:[/.]|$)", urlsplit(url).path, re.I))


def start_url(explicit, config, private_file):
    address = explicit
    if not address and private_file.exists():
        address = private_file.read_text(encoding="utf-8-sig").strip()
    if not address:
        return "https://www.zhihuishu.com/"
    if not allowed_url(address, config) or assessment_path(address):
        raise ValueError("课程地址不是允许的学习页面")
    return address


def read_with_browser_events(context, prompt, read=input):
    # input() on the Playwright thread prevents its cached URLs and page list
    # from receiving browser navigation events. Only stdin runs in the worker;
    # all Playwright calls remain on their owning thread.
    pending = getattr(context, "_course_assistant_pending_input", None)
    if pending is None:
        pending = {"completed": threading.Event(), "result": [], "errors": []}
        context._course_assistant_pending_input = pending

        def read_worker():
            try:
                pending["result"].append(read(prompt))
            except Exception as e:
                pending["errors"].append(e)
            finally:
                pending["completed"].set()

        threading.Thread(target=read_worker, daemon=True).start()
    else:
        # A Ctrl+C interrupted the event pump, not stdin. Reuse that reader.
        print("\n" + prompt, end="", flush=True)
    completed = pending["completed"]
    while not completed.is_set():
        pages = [p for p in context.pages if not p.is_closed()]
        if pages:
            pages[0].wait_for_timeout(100)
        else:
            completed.wait(.1)
    pages = [p for p in context.pages if not p.is_closed()]
    if pages:
        pages[0].wait_for_timeout(1)
    context._course_assistant_pending_input = None
    if pending["errors"]:
        raise pending["errors"][0]
    return pending["result"][0]


def select_learning_page(pages, config):
    candidates = [tab for tab in pages if not tab.is_closed()
                  and allowed_url(tab.url, config) and not assessment_path(tab.url)]
    video_pages = []
    for tab in candidates:
        try:
            scope = tab
            if config.frame_selector:
                frames = tab.locator(config.frame_selector)
                if frames.count() != 1:
                    continue
                frame = frames.element_handle().content_frame()
                if frame is None or not allowed_url(frame.url, config) or assessment_path(frame.url):
                    continue
                scope = frame
            videos = scope.locator(config.video_selector)
            if sum(videos.nth(i).is_visible() for i in range(videos.count())) == 1:
                video_pages.append(tab)
        except PlaywrightError:
            continue
    if len(video_pages) == 1:
        return video_pages[0]
    if len(video_pages) > 1:
        raise NeedsUser(f"检测到 {len(video_pages)} 个视频标签页，请只保留要播放的那一个")
    if len(candidates) == 1:
        # Preserve the specific selector/login diagnosis in Assistant.step().
        return candidates[0]
    if not candidates:
        hosts = set()
        for tab in pages:
            try:
                host = urlsplit(tab.url).hostname or ""
                if re.fullmatch(r"[a-z0-9.-]+\.zhihuishu\.com", host):
                    hosts.add(host)
            except ValueError:
                continue
        detail = "、".join(sorted(hosts)) or "无"
        raise NeedsUser(f"允许的学习标签页为 0 个。当前智慧树域名：{detail}。"
                        "请确认课程在脚本打开的 Edge 中；若是新的学习域，需核实后更新 allowed_hosts")
    raise NeedsUser(f"检测到 {len(candidates)} 个允许域标签页，但没有唯一可见视频。"
                    "请打开课程视频，或检查 video_selector 和 frame_selector")


def wait_for_learning_page(context, config, read=input):
    while True:
        try:
            return select_learning_page(context.pages, config)
        except NeedsUser as e:
            LOG.warning(str(e))
            command = read_with_browser_events(context,
                "请在这个 Edge 中处理好页面后按 Enter 重新识别，输入 q 退出：", read=read)
            if command.strip().lower() == "q":
                raise NeedsUser("用户取消识别课程页面")


class Assistant:
    def __init__(self, page, config, attempted_submissions=None):
        self.page, self.config = page, config
        self.attempted_submissions = attempted_submissions if attempted_submissions is not None else set()
        self.scope = page.frame_locator(config.frame_selector) if config.frame_selector else page
        self.halted = None
        self.last_progress = time.monotonic()
        self.last_time = None
        self.page.set_default_timeout(config.action_timeout_ms)

    def visible(self, locator):
        return [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]

    def click_one(self, locator, description):
        candidates = [x for x in self.visible(locator) if x.is_enabled()]
        if len(candidates) != 1:
            raise NeedsUser(f"{description}未找到唯一可见且可用的控件，请检查选择器")
        self.guard()
        candidates[0].click(timeout=self.config.action_timeout_ms)

    def guard(self):
        if not allowed_url(self.page.url, self.config):
            try:
                host = urlsplit(self.page.url).hostname or "空白或浏览器内部页面"
                if not re.fullmatch(r"[a-z0-9.-]+", host):
                    host = "无法识别的地址"
            except ValueError:
                host = "无法识别的地址"
            raise NeedsUser(f"脚本当前识别的域名为 {host}，不属于允许的智慧树学习域，已停止")
        if assessment_path(self.page.url):
            raise NeedsUser("当前路径疑似测试或考试页面，不执行操作")
        if self.config.frame_selector:
            frame = self.page.locator(self.config.frame_selector).element_handle().content_frame()
            if frame is None or not allowed_url(frame.url, self.config):
                raise NeedsUser("播放器 frame 域名不在允许范围")
            if assessment_path(frame.url):
                raise NeedsUser("播放器 frame 路径疑似测试或考试，不执行操作")
        for scope in (self.page, self.scope):
            blockers = scope.get_by_text(re.compile(
                r"请.*(?:验证码|安全验证)|拖动.*滑块|请先登录|登录(?:已|已?经)?过期|"
                r"无(?:访问|学习)权限|暂无权限|请先完成.*(?:测试|考试)|未完成.*(?:测试|考试)"))
            if self.visible(blockers) or self.visible(scope.locator('input[type="password"]')):
                raise NeedsUser("发现登录、验证码、权限或前置测试提示，请手动处理")

    def dialogs(self):
        dialogs = self.visible(self.scope.locator(
            f":is({self.config.dialog_selector}, .ai-class-exercise-dialog, .ai-notice-dialog):visible"))
        roots = (self.visible(self.scope.locator(".ai-class-exercise-dialog:visible")) +
                 self.visible(self.scope.locator(".ai-notice-dialog:visible")))
        canonical = []
        for dialog in dialogs:
            for root in roots:
                relation = dialog.evaluate("""(el, root) => el === root || el.contains(root) ||
                    (root.contains(el) && el.matches('.ques-list, .el-dialog__body') &&
                     !el.matches('.el-dialog, .ant-modal, .van-popup'))""", root.element_handle())
                if relation:
                    dialog = root
                    break
            if not any(dialog.evaluate("(el, other) => el === other", d.element_handle()) for d in canonical):
                canonical.append(dialog)
        # Retain nested independent dialogs as separate blockers; don't discard a quiz's header.
        return [d for d in canonical if d.evaluate("el => el.matches('.ai-class-exercise-dialog, .ai-notice-dialog')")
            or not any(d.evaluate("(el, child) => el !== child && el.contains(child)", other.element_handle())
                       for other in canonical)]

    def state(self):
        deadline = time.monotonic() + self.config.navigation_timeout_ms / 1000
        while True:
            videos = self.visible(self.scope.locator(self.config.video_selector))
            if len(videos) == 1:
                state = videos[0].evaluate("v => ({time:v.currentTime, paused:v.paused, ended:v.ended, "
                    "rate:v.playbackRate, ready:v.readyState, error:!!v.error, src:v.currentSrc})")
                if state["ready"] >= 2 or state["error"] or state["ended"]:
                    return state
            if time.monotonic() >= deadline:
                raise RetryableTimeout(f"等待播放器加载超时，可见视频 {len(videos)} 个。请检查 video_selector、网络或页面提示")
            self.guard()
            if self.dialogs():
                raise NeedsUser("等待视频加载时出现弹窗，请手动检查后重试")
            self.page.wait_for_timeout(100)

    def play(self):
        before = self.state()
        if before["ended"]:
            return
        if self.ensure_playback_rate() is False:
            return
        for attempt in range(self.config.max_resume_attempts):
            self.guard()
            if self.dialogs():
                if self.learning_dialog_pending():
                    return
                raise NeedsUser("播放前仍有弹窗，请手动处理")
            s = self.state()
            if s["ended"]:
                return
            if s["paused"]:
                if self.click_play_control() is False:
                    return
            start = self.state()
            deadline = time.monotonic() + self.config.probe_seconds
            while time.monotonic() < deadline:
                self.page.wait_for_timeout(100)
                self.guard()
                now = self.state()
                if now["rate"] != PLAYBACK_RATE:
                    raise RetryableTimeout("播放器未保持 1.5 倍速，将重新检查倍速菜单")
                if now["ended"] or (not now["paused"] and now["time"] > start["time"] + .05):
                    self.last_time = now["time"]
                    self.last_progress = time.monotonic()
                    LOG.info("已确认视频时间实际前进")
                    return
                if self.dialogs():
                    # Let the main loop identify the new popup, without further playback clicks.
                    return
        raise NeedsUser("播放恢复失败或视频时间没有前进，已停止有限重试")

    def ensure_playback_rate(self):
        if self.state()["rate"] == PLAYBACK_RATE:
            return True
        if self.hover_play_surface() is False:
            return False
        boxes = self.scope.locator("#container .speedBox, #vjs_container .speedBox, .videoArea .speedBox")
        visible = self.visible(boxes)
        if len(visible) != 1:
            raise NeedsUser("未找到唯一可见倍速菜单，请确认课程是否开放 1.5 倍速")
        visible[0].hover(timeout=self.config.action_timeout_ms)
        self.guard()
        if self.dialogs():
            if self.learning_dialog_pending():
                return False
            raise NeedsUser("设置倍速时出现弹窗，请手动处理")
        option = visible[0].locator('.speedList [rate="1.5"]')
        self.click_one(option, "1.5 倍速选项")
        deadline = time.monotonic() + self.config.action_timeout_ms / 1000
        while self.state()["rate"] != PLAYBACK_RATE:
            self.guard()
            if self.dialogs():
                return False
            if time.monotonic() >= deadline:
                raise RetryableTimeout("点击倍速菜单后未确认 1.5 倍速")
            self.page.wait_for_timeout(100)
        LOG.info("已通过播放器菜单设置 1.5 倍速")
        return True

    def hover_play_surface(self):
        videos = self.visible(self.scope.locator(self.config.video_selector))
        if len(videos) != 1:
            raise NeedsUser("显示播放控件前未找到唯一视频")
        surface = videos[0]
        for selector in ("#container", "#vjs_container", ".videoArea"):
            containers = self.visible(self.scope.locator(selector))
            if len(containers) == 1 and containers[0].evaluate(
                    "(el, video) => el.contains(video)", videos[0].element_handle()):
                surface = containers[0]
                break
        self.guard()
        if self.learning_dialog_pending():
            return False
        try:
            surface.hover(timeout=self.config.action_timeout_ms)
        except PlaywrightError:
            if self.learning_dialog_pending():
                return False
            raise
        return True

    def click_play_control(self):
        if self.hover_play_surface() is False:
            return False
        deadline = time.monotonic() + self.config.action_timeout_ms / 1000
        while True:
            self.guard()
            if self.dialogs():
                if self.learning_dialog_pending():
                    return False
                raise NeedsUser("显示播放控件时出现弹窗，请处理后重试")
            # Prefer the verified custom control if both small and large play controls appear.
            primary = self.scope.locator("#container .controlsBar #playButton")
            semantic = self.scope.get_by_role("button", name=re.compile(r"^(?:播放|继续播放|开始播放|Play|Resume)$", re.I))
            configured = self.scope.locator(self.config.play_selector)
            for locator in (primary, semantic, configured):
                enabled = [el for el in self.visible(locator) if el.is_enabled()]
                if len(enabled) == 1:
                    self.click_one(locator, "播放按钮")
                    return
            if time.monotonic() >= deadline:
                raise NeedsUser("悬停后仍未找到唯一可用播放控件，请检查 play_selector")
            self.page.wait_for_timeout(100)

    def learning_dialog_pending(self):
        dialogs = self.dialogs()
        if len(dialogs) != 1:
            return False
        dialog = dialogs[0]
        return dialog.evaluate("el => el.matches('.ai-notice-dialog, .ai-class-exercise-dialog')")

    def handle_intro(self, dialog):
        prologues = self.visible(dialog.locator(".content-wrapper .text"))
        if len(prologues) != 1:
            raise NeedsUser("引导层未找到唯一提示内容，不自动点击")
        text = re.sub(r"[\s，,！!。]", "", prologues[0].inner_text())
        if text not in ("videoConfigTip01", "同学我们对刚才学的知识点进行一个随堂练习"):
            raise NeedsUser("这个 AI引导层不是已确认的随堂练习提示，不自动点击")
        self.click_one(dialog.locator(".content-wrapper .btn").filter(has_text=re.compile(r"^\s*好的\s*$")),
                       "随堂练习引导的好的按钮")
        dialog.wait_for(state="hidden", timeout=self.config.action_timeout_ms)
        LOG.info("已确认随堂练习引导，等待题目加载")
        deadline = time.monotonic() + self.config.navigation_timeout_ms / 1000
        while time.monotonic() < deadline:
            self.guard()
            dialogs = self.dialogs()
            if len(dialogs) > 1:
                raise RetryableDialogs("引导后出现多个独立弹窗，等待重新识别")
            if dialogs:
                candidate = dialogs[0]
                title = candidate.get_by_text(re.compile(r"^\s*AI\s*随堂练习\s*$"))
                if self.visible(title):
                    if not candidate.evaluate("el => el.matches('.ai-class-exercise-dialog')") or self.visible(
                            candidate.locator(".ques-list .item")):
                        return
                elif not candidate.evaluate("el => el.matches('.ai-class-exercise-dialog')"):
                    raise NeedsUser("引导后出现未知弹窗，请手动处理")
            self.page.wait_for_timeout(100)
        raise RetryableTimeout("引导已确认，但题目未在等待时间内加载，请检查后重试")

    def quiz(self, dialog):
        deadline = time.monotonic() + self.config.action_timeout_ms / 1000
        while True:
            candidates = self.dialogs()
            if len(candidates) > 1:
                raise RetryableDialogs("弹窗加载期间出现多个独立弹窗，等待重新识别")
            if candidates:
                dialog = candidates[0]
                text = dialog.inner_text()
                if self.visible(dialog.get_by_text(re.compile(r"^\s*AI\s*随堂练习\s*$"))):
                    break
            if time.monotonic() >= deadline:
                raise NeedsUser("弹窗中未识别到 AI随堂练习标题，不自动点击")
            self.guard()
            self.page.wait_for_timeout(100)
        if dialog.evaluate("el => el.matches('.ai-class-exercise-dialog')"):
            if len(self.visible(dialog.locator(".ques-list > .el-scrollbar .item, .ques-list .item"))) != 1:
                raise NeedsUser("当前 AI弹窗包含多题或题目尚未加载，暂需手动作答")
        if re.search(r"章末|考试|考核|成绩|计分|得分|分值", text.replace("不计分", "")):
            raise NeedsUser("弹窗含计分或测试标记，不自动作答")
        if re.search(r"多选|不定项|填空|问答|简答", text) or not re.search(r"判断题|单选题", text):
            raise NeedsUser("仅支持明确标注的判断题和单选题，其他题型需手动处理")
        if self.has_feedback(dialog):
            if self.is_completed_platform_quiz(dialog):
                self.close_completed_quiz(dialog)
                LOG.info("已确认随堂练习处于已提交状态，关闭结果层并检查播放状态")
                return
            raise NeedsUser("练习有作答反馈，但未确认完整的已提交状态，不重复提交，请手动确认")
        options = self.visible(dialog.locator(self.config.option_selector))
        if not 2 <= len(options) <= 8 or any(not o.is_enabled() for o in options):
            raise NeedsUser("无法确认有效单选选项，请调整 option_selector")
        # Require readable option content; don't click arbitrary blank decorative nodes.
        if any(not o.inner_text().strip() for o in options):
            raise NeedsUser("选项缺少可见文字，请手动处理")
        stems = self.visible(dialog.locator(self.config.question_selector))
        # Stable question text/type/options only; exclude errors, hints and button state.
        identity = [re.findall(r"判断题|单选题", text)[0],
                    [re.sub(r"\s+", "", stem.inner_text()) for stem in stems],
                    [re.sub(r"\s+", "", option.inner_text()) for option in options]]
        fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()
        if fingerprint in self.attempted_submissions:
            raise NeedsUser("本次运行已经尝试提交过这道练习，请手动确认作答状态，不会再次提交")
        self.guard()
        selected = random.choice(options)
        selected.click()
        deadline = time.monotonic() + self.config.action_timeout_ms / 1000
        while not selected.evaluate("(el, selector) => el.matches(selector) || !!el.querySelector(selector)",
                                    self.config.selected_option_selector):
            if time.monotonic() >= deadline:
                raise NeedsUser("点击选项后未确认选中状态，不提交，请检查选择器")
            self.guard()
            self.page.wait_for_timeout(100)
        watcher = self.watch_feedback(dialog)
        try:
            self.attempted_submissions.add(fingerprint)
            self.click_one(dialog.get_by_role("button", name="提交作答", exact=True), "提交作答按钮")
            # Never retry submission. Observe UI feedback even if the platform immediately closes it.
            deadline = time.monotonic() + self.config.action_timeout_ms / 1000
            while time.monotonic() < deadline:
                self.guard()
                confirmed = watcher.evaluate("state => state.seen")
                visible = dialog.is_visible()
                if confirmed or (visible and self.has_feedback(dialog)):
                    self.close_completed_quiz(dialog)
                    LOG.info("AI随堂练习已提交，已确认新反馈并检查播放状态")
                    return
                if not visible:
                    raise NeedsUser("提交后弹窗消失但未确认反馈，请手动检查，不重复作答")
                self.page.wait_for_timeout(100)
            raise NeedsUser("作答已提交但未确认反馈，不再重复提交，请检查页面")
        finally:
            watcher.evaluate("state => state.disconnect()")
            watcher.dispose()

    def is_completed_platform_quiz(self, dialog):
        if not dialog.evaluate("el => el.matches('.ai-class-exercise-dialog')"):
            return False
        submitted = self.visible(dialog.locator(".dialog-footer .btn.is-finish"))
        answers = self.visible(dialog.locator(".ques-list .item .correct-ops"))
        return (len(submitted) == 1 and submitted[0].inner_text().strip() == "已提交"
                and len(answers) == 1
                and bool(re.match(r"^\s*正确答案\s*[:：]\s*\S", answers[0].inner_text())))

    def close_completed_quiz(self, dialog):
        self.guard()
        if len(self.dialogs()) > 1:
            raise RetryableDialogs("关闭已完成练习前出现多个弹窗，等待重新识别")
        if dialog.is_visible():
            original = dialog.element_handle()
            close = dialog.locator(self.config.close_selector)
            if not self.visible(close):
                close = dialog.get_by_role("button", name=re.compile(r"^(?:关闭|继续学习|继续播放|完成)$"))
            try:
                self.click_one(close, "已完成练习的关闭按钮")
            except (PlaywrightError, NeedsUser):
                # The platform can automatically close between feedback and this click.
                if original and original.is_visible():
                    raise
                self.guard()
            if original:
                original.wait_for_element_state("hidden", timeout=self.config.action_timeout_ms)
                original.dispose()
        self.play()

    def watch_feedback(self, dialog):
        # Passive DOM observation only: no DOM writes or calls to platform internals.
        return dialog.evaluate_handle("""(el, selector) => {
            const state = {seen:false};
            const result = node => node.nodeType === 1 && node.matches(selector) &&
                /正确|错误|提交成功|作答完成|已提交/.test(node.textContent || '');
            const locallyVisible = node => {
                // The root may have just auto-closed; inner hidden nodes still don't count.
                for (let parent=node; parent && parent!==el; parent=parent.parentElement) {
                    const style=getComputedStyle(parent);
                    if (parent.hidden || style.display==='none' ||
                        style.visibility==='hidden' || style.visibility==='collapse' || style.opacity==='0')
                        return false;
                }
                return el.contains(node);
            };
            const observer = new MutationObserver(records => {
                for (const node of el.querySelectorAll(selector)) {
                    if (node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden' && result(node))
                        state.seen = true;
                }
                // New result nodes can be added immediately before automatic close.
                for (const record of records) for (const node of record.addedNodes) {
                    if (result(node) && locallyVisible(node)) state.seen = true;
                    if (node.nodeType === 1 && [...node.querySelectorAll(selector)].some(
                        item => result(item) && locallyVisible(item))) state.seen = true;
                }
            });
            observer.observe(el, {subtree:true, childList:true, characterData:true, attributes:true});
            state.disconnect = () => observer.disconnect();
            return state;
        }""", self.config.feedback_selector)

    def has_feedback(self, dialog):
        feedback = self.visible(dialog.locator(self.config.feedback_selector))
        explicit = self.visible(dialog.get_by_text(re.compile(
            r"^(?:回答正确|回答错误|作答正确|作答错误|提交成功|作答完成|正确答案[:：].*)$")))
        return bool(explicit or any(re.search(r"正确|错误|提交成功|作答完成|已提交", x.inner_text()) for x in feedback))

    def next_video(self):
        self.guard()
        current = self.scope.locator(self.config.current_selector)
        if current.count() != 1:
            raise NeedsUser("目录未找到唯一当前视频，停止切换")
        current_handle = current.element_handle()
        chapters = self.scope.locator(self.config.chapter_selector)
        chapter_index = None
        for i in range(chapters.count()):
            if chapters.nth(i).evaluate("(el, arg) => el === arg.current.closest(arg.selector)",
                    {"current": current_handle, "selector": self.config.chapter_selector}):
                chapter_index = i
                break
        if chapter_index is None:
            raise NeedsUser("未找到当前视频的章节容器，请检查 chapter_selector")
        target = None
        seen_current = False
        for item in self.video_items(chapters.nth(chapter_index)):
            if item.evaluate("(el, current) => el === current", current_handle):
                seen_current = True
            elif seen_current:
                target = item
                break
        if not seen_current:
            raise NeedsUser("当前视频不在章节视频列表中")
        if target is not None and not target.is_visible():
            self.open_chapter(chapters.nth(chapter_index))
        if target is None:
            # Open only the next relevant chapter. Opening all chapters breaks accordions.
            for i in range(chapter_index + 1, chapters.count()):
                chapter = chapters.nth(i)
                if chapter.evaluate("el => !!el.closest('.test-box')"):
                    continue
                headers = self.chapter_headers(chapter)
                if not headers:
                    continue
                self.open_chapter(chapter)
                deadline = time.monotonic() + self.config.navigation_timeout_ms / 1000
                while time.monotonic() < deadline:
                    self.guard()
                    if self.dialogs():
                        raise NeedsUser("展开章节后出现弹窗或前置限制，请手动处理")
                    candidates = self.video_items(chapter)
                    if candidates:
                        target = candidates[0]
                        break
                    self.page.wait_for_timeout(100)
                if target is None:
                    raise NeedsUser("下一章未加载出视频，可能有前置测试，请手动检查")
                break
        if target is None:
            raise NeedsUser("可见目录没有后续视频，可能已完成或章节尚未加载，请检查")
        target.wait_for(state="visible", timeout=self.config.action_timeout_ms)
        if not target.is_enabled():
            raise NeedsUser("下一条视频不可用，可能存在章节前置限制")
        old = self.state()
        self.click_one(target, "下一视频目录项")
        deadline = time.monotonic() + self.config.navigation_timeout_ms / 1000
        while time.monotonic() < deadline:
            self.guard()
            if self.dialogs():
                raise NeedsUser("切换视频后出现弹窗或前置限制，请手动处理")
            s = self.state()
            changed = target.evaluate("(el, selector) => el.matches(selector)", self.config.current_selector)
            if changed and not s["ended"] and (s["src"] != old["src"] or s["time"] < old["time"]):
                self.last_time = None
                self.last_progress = time.monotonic()
                self.play()
                LOG.info("已切换下一目录视频，并检查了播放状态")
                return
            self.page.wait_for_timeout(100)
        raise NeedsUser("点击目录后未确认视频切换，停止重试，请检查前置限制")

    def video_items(self, chapter):
        items = chapter.locator(self.config.item_selector)
        return [items.nth(i) for i in range(items.count())
            if not items.nth(i).evaluate("el => !!el.closest('.test-box')")
            and not re.search(r"测试|考试|考核", items.nth(i).inner_text())]

    def chapter_headers(self, chapter):
        return [h for h in self.visible(chapter.locator(self.config.chapter_header_selector))
            if not h.evaluate("el => !!el.closest('.test-box')")
            and not re.search(r"测试|考试|考核", h.inner_text())]

    def open_chapter(self, chapter):
        headers = self.chapter_headers(chapter)
        if len(headers) != 1:
            raise NeedsUser("章节未找到唯一安全折叠标题，请检查 chapter_header_selector")
        if headers[0].get_attribute("aria-expanded") == "false":
            self.click_one(headers[0], "章节折叠标题")

    def step(self):
        if self.halted:
            raise NeedsUser(self.halted)
        try:
            self.guard()
            dialogs = self.dialogs()
            if dialogs:
                if len(dialogs) != 1:
                    raise RetryableDialogs("检测到多个弹窗，等待重新识别")
                if dialogs[0].evaluate("el => el.matches('.ai-notice-dialog')"):
                    self.handle_intro(dialogs[0])
                    return "intro"
                self.quiz(dialogs[0])
                return "quiz"
            s = self.state()
            if s["error"]:
                raise NeedsUser("视频加载错误，请手动检查网络或权限")
            if s["ended"]:
                self.next_video()
                return "next"
            if s["paused"] or s["rate"] != PLAYBACK_RATE:
                self.play()
            elif self.last_time is None or s["time"] > self.last_time + .05:
                self.last_time = s["time"]
                self.last_progress = time.monotonic()
            elif time.monotonic() - self.last_progress >= self.config.stall_seconds:
                raise NeedsUser("视频播放时间持续没有前进，请检查网络或弹窗")
            return "playing"
        except NeedsUser as e:
            self.halted = str(e)
            raise
        except PlaywrightTimeout:
            self.halted = "浏览器控件操作超时，将重新识别当前页面"
            raise RetryableTimeout(self.halted) from None
        except PlaywrightError:
            self.halted = "浏览器控件操作失败或超时。为避免重复提交，已停止，请检查选择器和页面"
            raise NeedsUser(self.halted) from None


def run_session(context, config, destination, read=input, initial_navigation=True,
                config_path=None, screenshot_dir=None):
    page = context.pages[0] if context.pages else None
    assistant = None
    attempts = set()
    action = "open" if initial_navigation else None
    ready = False
    auto_retries = 0
    while True:
        try:
            if assistant is None and config_path:
                try:
                    config = Config.load(config_path)
                except (ValueError, OSError, TypeError):
                    raise NeedsUser("配置文件读取失败，请修正后重试") from None
            if action:
                if page is None or page.is_closed():
                    page = context.new_page()
                if action == "refresh" and allowed_url(page.url, config) and not assessment_path(page.url):
                    page.reload(wait_until="domcontentloaded", timeout=config.navigation_timeout_ms)
                    LOG.info("已刷新当前课程页，重新识别播放状态")
                else:
                    if not allowed_url(destination, config) and destination != "https://www.zhihuishu.com/":
                        raise NeedsUser("配置的课程地址不在允许域内，请修正配置")
                    page.goto(destination, wait_until="domcontentloaded", timeout=config.navigation_timeout_ms)
                action = None
            if not ready:
                LOG.info("启动实例 %s，已打开配置页面，等待用户确认", os.getpid())
                print("请在新打开的 Edge 中手动登录，进入课程视频页，并选择要开始的视频。")
                read_with_browser_events(context, "页面准备好后按 Enter 开始。Ctrl+C 暂停。", read=read)
                ready = True
            if assistant is None:
                page = select_learning_page(context.pages, config)
                assistant = Assistant(page, config, attempted_submissions=attempts)
                LOG.info("开始辅助播放，只在自然结束时切换视频")
            assistant.step()
            page.wait_for_timeout(config.poll_seconds * 1000)
            if auto_retries:
                LOG.info("已恢复正常运行，自动重试计数清零")
            auto_retries = 0
        except (NeedsUser, PlaywrightError, KeyboardInterrupt) as e:
            if isinstance(e, (RetryableTimeout, RetryableDialogs, PlaywrightTimeout)):
                if auto_retries < 5:
                    auto_retries += 1
                    reason = "检测到多个弹窗" if isinstance(e, RetryableDialogs) else "操作超时"
                    LOG.warning("%s，自动重试 %s/5，保留当前页面和提交记录", reason, auto_retries)
                    assistant = None
                    try:
                        if page is not None:
                            page.wait_for_timeout(1000)
                        continue
                    except (PlaywrightError, KeyboardInterrupt) as interrupted:
                        e = interrupted
                else:
                    LOG.warning("自动重试 5 次仍未恢复，转入手动重试菜单")
            reason = str(e) if isinstance(e, NeedsUser) else (
                "用户已暂停" if isinstance(e, KeyboardInterrupt) else "页面操作失败或超时，已暂停，请检查页面或刷新")
            LOG.warning(reason)
            if screenshot_dir and page and not page.is_closed():
                try:
                    page.screenshot(path=str(screenshot_dir / "stop.png"), timeout=config.action_timeout_ms)
                except PlaywrightError:
                    LOG.warning("截图未保存")
            # Keep browser/context and attempted submissions across every manual retry.
            assistant = None
            ready = True
            while True:
                try:
                    command = read_with_browser_events(context,
                        "已暂停，浏览器保留。Enter 重试 | r 刷新后重试 | q 退出：", read=read).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    return 0
                if command == "q":
                    return 0
                if command in ("", "r"):
                    auto_retries = 0
                    action = "refresh" if command == "r" else None
                    break
                print("请输入 r 刷新、q 退出，或直接按 Enter 重试。")


def main():
    parser = argparse.ArgumentParser(description="智慧树知到网页版视频辅助播放")
    parser.add_argument("--url", help="课程播放页 HTTPS 地址，省略则手动进入")
    parser.add_argument("--config", type=Path, help="JSON 选择器及等待时间配置")
    parser.add_argument("--screenshot-on-stop", action="store_true", help="停止时保存本地截图，可能含个人资料")
    args = parser.parse_args()
    try:
        config = Config.load(args.config)
        destination = start_url(args.url, config, ROOT / ".runtime" / "course-url.txt")
    except (ValueError, OSError, TypeError) as e:
        # Don't echo untrusted URLs or config values that may contain credentials.
        print("配置或课程 URL 无效，请检查配置字段、域名和数值。")
        return 2
    runtime = ROOT / ".runtime"
    runtime.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(runtime / "assistant.log", encoding="utf-8")])
    context = None
    with sync_playwright() as p:
        try:
            context = p.chromium.launch_persistent_context(str(runtime / "profile"),
                channel="msedge", headless=False, no_viewport=True,
                args=["--start-maximized"])
            return run_session(context, config, destination, config_path=args.config,
                               screenshot_dir=runtime if args.screenshot_on_stop else None)
        except (NeedsUser, PlaywrightError, KeyboardInterrupt) as e:
            reason = str(e) if isinstance(e, NeedsUser) else (
                "用户已停止" if isinstance(e, KeyboardInterrupt) else "浏览器启动或连接失败，请检查 Edge")
            LOG.warning(reason)
            return 1
        finally:
            if context:
                try:
                    context.close()
                except PlaywrightError:
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
