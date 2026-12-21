"""学习通网页版正常视频辅助播放。JavaScript 仅用于读取媒体和目录状态。"""
import argparse
import json
import logging
import re
import time
from itertools import combinations
from dataclasses import dataclass, fields
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError, sync_playwright
from course_assistant import NeedsUser, read_with_browser_events

ROOT=Path(__file__).resolve().parent
RUNTIME=ROOT/'.runtime/chaoxing'
LOG=logging.getLogger('chaoxing_assistant')


class RetryableError(NeedsUser):
    """Transient playback or page failure, safe to recheck without resubmitting quizzes."""


@dataclass
class ChaoxingConfig:
    action_timeout_ms: int = 5000
    load_timeout_ms: int = 15000
    quiz_feedback_timeout_ms: int = 20000
    playback_rate: int = 2
    auto_retry_limit: int = 5
    auto_retry_delay_seconds: float = 2
    probe_seconds: float = 3
    poll_seconds: float = 1
    stall_seconds: float = 30
    allowed_hosts: tuple = ('mooc1.chaoxing.com','mooc2-ans.chaoxing.com',
                            'mooc1-1.chaoxing.com','mooc1-2.chaoxing.com')
    video_selector: str = 'video'
    play_selector: str = '.vjs-big-play-button, .vjs-play-control'
    catalog_selector: str = '.posCatalog_select[id^="cur"]:not(.firstLayer)'
    current_selector: str = '.posCatalog_select.posCatalog_active'
    catalog_click_selector: str = '.posCatalog_name'
    dialog_selector: str = '[role="dialog"], .layui-layer, .ans-timelineobjects, .ans-timelineobject'

    def __post_init__(self):
        if type(self.auto_retry_limit) is not int or not 0<=self.auto_retry_limit<=5:
            raise ValueError('auto_retry_limit 必须为 0 到 5 的整数')
        if type(self.playback_rate) not in (int,float) or self.playback_rate not in (1,2):
            raise ValueError('playback_rate 只支持 1 或 2')
        for name in ('action_timeout_ms','load_timeout_ms','quiz_feedback_timeout_ms','probe_seconds','poll_seconds','stall_seconds','auto_retry_delay_seconds'):
            if not isinstance(getattr(self,name),(int,float)) or getattr(self,name)<=0:
                raise ValueError('等待参数必须为正数')
        if not self.allowed_hosts or any(not isinstance(h,str) or not re.fullmatch(
                r'[a-z0-9-]+(?:\.[a-z0-9-]+)*\.chaoxing\.com',h) for h in self.allowed_hosts):
            raise ValueError('只允许明确列出的 chaoxing.com 子域名')

    @classmethod
    def load(cls,path):
        if not path:return cls()
        data=json.loads(Path(path).read_text(encoding='utf-8-sig'))
        if not isinstance(data,dict) or set(data)-{f.name for f in fields(cls)}:
            raise ValueError('配置格式或字段无效')
        return cls(**data)


def assessment_url(url):
    return bool(re.search(r'/(?:work|exam|examination|test|quiz)(?:[/.]|$)',urlsplit(url).path,re.I))


def allowed_learning_url(url, config):
    try:
        parts=urlsplit(url)
        return (parts.scheme=='https' and parts.hostname in config.allowed_hosts
                and parts.port in (None,443) and not parts.username and not parts.password
                and not assessment_url(url))
    except ValueError:
        return False


class ChaoxingAssistant:
    def __init__(self, page, config):
        self.page, self.config = page, config
        self.active_frame=None
        self.active_element=None
        self.active_url=None
        self.catalog_owner=None
        self.completed_frames=set()
        self.last_time=None
        self.last_progress=time.monotonic()
        self.halted=None
        self.quiz_attempts=getattr(page,'_chaoxing_quiz_attempts',{})
        page._chaoxing_quiz_attempts=self.quiz_attempts
        page.set_default_timeout(config.action_timeout_ms)

    @staticmethod
    def visible(locator):
        return [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]

    def visible_frame(self,frame):
        if frame.is_detached():return False
        cursor=frame
        while cursor.parent_frame:
            if not cursor.frame_element().is_visible():return False
            cursor=cursor.parent_frame
        return True

    def trusted_frame(self,frame):
        cursor=frame
        while cursor:
            if not allowed_learning_url(cursor.url,self.config):return False
            cursor=cursor.parent_frame
        return True

    def frames(self):
        result=[]
        for frame in self.page.frames:
            try:
                if self.visible_frame(frame) and self.trusted_frame(frame):result.append(frame)
            except PlaywrightError:
                if not frame.is_detached():raise
        return result

    def notice_button(self,container):
        if not container.is_visible():return None
        text=container.inner_text().strip()
        if (not 5<len(text)<=600 or not re.search(r'提醒|提示|播放|倍速|视频|笔记|观看',text)
                or re.search(r'验证码|安全验证|密码|登录|权限|协议|隐私|授权|考试|测验|作业|必须|强制|人脸',text)
                or container.locator('input,textarea,select,.ans-videoquiz,.tkItem').count()):
            return None
        buttons=self.visible(container.get_by_text(re.compile(r'^(?:我)?知道了$')))
        return buttons[0] if len(buttons)==1 else None

    def dismiss_notices(self,frames):
        for frame in frames:
            for button in self.visible(frame.get_by_text(re.compile(r'^(?:我)?知道了$'))):
                container=button
                for _ in range(5):
                    container=container.locator('..')
                    if container.evaluate("el=>['BODY','HTML'].includes(el.tagName)"):break
                    if self.notice_button(container) is None:continue
                    self.interact((frame,None),button,'click')
                    deadline=time.monotonic()+self.config.action_timeout_ms/1000
                    while button.is_visible():
                        if time.monotonic()>=deadline:
                            raise RetryableError('点击我知道了后提醒仍未关闭，将重试')
                        self.page.wait_for_timeout(50)
                    LOG.info('已关闭视频播放或笔记提醒，再继续操作播放器')
                    break

    def guard(self,handle_quiz=True):
        if not allowed_learning_url(self.page.url,self.config):
            raise NeedsUser('当前不是允许的学习通学习页，请手动登录或离开测试页面后重试')
        for frame in self.page.frames:
            if not frame.is_detached() and assessment_url(frame.url) and self.visible_frame(frame):
                raise NeedsUser('发现可见的作业或测试页面，请手动处理，不自动作答')
        quizzes=[]
        frames=self.frames()
        for frame in frames:
            blockers=frame.get_by_text(re.compile(r'请.*(?:验证码|安全验证)|拖动.*滑块|请先登录|登录.*过期|'
                r'无访问权限|暂无权限|请先完成.*(?:测试|测验|考试)|必须完成.*任务'))
            if self.visible(blockers) or self.visible(frame.locator('input[type="password"]')):
                raise NeedsUser('发现登录、验证码、权限或前置任务提示，请手动处理后按 Enter')
            roots=self.visible(frame.locator('.ans-videoquiz'))
            known=(len(roots)==1 and urlsplit(frame.url).path=='/ananas/modules/video/index.html'
                   and len(self.visible(frame.locator('video')))==1)
            for dialog in self.visible(frame.locator(self.config.dialog_selector)):
                if self.notice_button(dialog) is not None:continue
                if not known or not dialog.evaluate('''el=>el.matches('.ans-timelineobjects,.ans-timelineobject')
                    && el.querySelectorAll('.ans-videoquiz').length===1'''):
                    raise NeedsUser('发现题目或未知弹窗，请手动处理后重试')
            if roots:
                if not known:raise NeedsUser('无法确认视频弹题结构，请手动处理')
                quizzes.append((frame,roots[0]))
        if len(quizzes)>1:raise NeedsUser('同时发现多个视频弹题，请手动处理')
        self.dismiss_notices(frames)
        if quizzes and handle_quiz:self.handle_quiz(*quizzes[0])

    def quiz_click(self,frame,locator):
        self.guard(handle_quiz=False)
        self.interact((frame,None),locator,'click')

    def handle_quiz(self,frame,root):
        title=root.locator('.tkTopic_title')
        options=root.locator('.ans-videoquiz-opt label:visible')
        kind=title.inner_text().strip() if title.count()==1 else ''
        multiple=kind=='多选题'
        input_type='checkbox' if multiple else 'radio'
        if (kind not in ('单选题','判断题','多选题')
                or root.locator('.tkItem').count()!=1 or not 2<=options.count()<=8
                or (kind=='判断题' and options.count()!=2)
                or root.locator('input').count()!=options.count()
                or any(options.nth(i).locator(f'input[type="{input_type}"]').count()!=1
                       for i in range(options.count()))):
            raise NeedsUser('当前弹题类型与选项结构不匹配，请手动处理')
        sizes=list(range(2,options.count()+1))+[1] if multiple else [1]
        candidates=[choice for size in sizes for choice in combinations(range(options.count()),size)]
        fingerprint=(self.catalog_key(),frame.url,kind,root.locator('.tkItem_title').inner_text(),
                     tuple(options.all_inner_texts()))
        progress=self.quiz_attempts.setdefault(fingerprint,{'next':0,'pending':False,'continued':False})
        def correct():
            feedback=root.locator('#spanHas:visible, #spanHas .spanHas:visible, #spanHas #InteractiveQuizTip:visible')
            return any(re.search(r'答对|回答正确',text) for text in feedback.all_inner_texts())
        def finish():
            button=root.locator('#videoquiz-continue:visible')
            if button.count()!=1:raise NeedsUser('已答对，但继续学习按钮尚未就绪，请重试')
            if progress['continued']:raise NeedsUser('已点击继续学习，弹窗仍未关闭，请手动检查')
            progress['continued']=True
            self.quiz_click(frame,button)
            deadline=time.monotonic()+self.config.action_timeout_ms/1000
            while root.is_visible():
                self.guard(handle_quiz=False)
                if time.monotonic()>=deadline:raise NeedsUser('点击继续学习后弹窗未关闭，请手动检查')
                self.page.wait_for_timeout(50)
            LOG.info('视频弹题已确认答对，已点击继续学习')
        if correct():finish();return
        if progress['pending']:
            raise NeedsUser('上次提交结果尚未确认，请手动处理当前题目，避免重复提交')
        while progress['next']<len(candidates):
            self.guard(handle_quiz=False)
            if correct():finish();return
            submit=root.locator('#videoquiz-submit:visible')
            if submit.count()!=1:raise NeedsUser('题目未开放提交，可能要求回看，请手动处理')
            index=progress['next']
            selected=candidates[index]
            if multiple:
                # Remove the previous combination before selecting the next one.
                for wanted in (False,True):
                    for i in range(options.count()):
                        if (i in selected)!=wanted:continue
                        checkbox=options.nth(i).locator('input[type="checkbox"]')
                        if checkbox.is_checked()!=wanted:self.quiz_click(frame,options.nth(i))
                actual=tuple(i for i in range(options.count())
                             if options.nth(i).locator('input[type="checkbox"]').is_checked())
                if actual!=selected:raise NeedsUser('多选题勾选状态与本次组合不一致，停止提交')
            else:
                self.quiz_click(frame,options.nth(selected[0]))
            # Observe only feedback/control mutations, never modify the page or call quiz APIs.
            root.evaluate('''el=>{
              el.__assistantFeedbackObserver?.disconnect();el.__assistantFeedbackChanges=0;
              el.__assistantFeedbackObserver=new MutationObserver(records=>{
                for(const r of records){const target=r.target.nodeType===1?r.target:r.target.parentElement;
                  if(target?.closest('#spanHas,#spanNot,#spanNotBack,#spanNotBackPoint'))
                    el.__assistantFeedbackChanges++;
                }
              });
              el.__assistantFeedbackObserver.observe(el,{subtree:true,attributes:true,childList:true,characterData:true});
            }''')
            progress['pending']=True
            submitted_requests=set()
            response_results=[]
            def observe_request(request):
                try:
                    parameters=parse_qs(urlsplit(request.url).query,keep_blank_values=True)
                    parameters.update(parse_qs(request.post_data or '',keep_blank_values=True))
                    if (request.frame is frame and request.method in ('GET','POST')
                            and allowed_learning_url(request.url,self.config)
                            and 'answerContent' in parameters):
                        submitted_requests.add(request)
                except PlaywrightError:pass
            def observe_response(response):
                if response.request not in submitted_requests or not response.ok:return
                try:
                    result=response.json()
                    if isinstance(result,dict) and type(result.get('isRight')) is bool:
                        response_results.append(result['isRight'])
                except (PlaywrightError,ValueError):pass
            self.page.on('request',observe_request)
            self.page.on('response',observe_response)
            try:
                self.quiz_click(frame,submit)
                LOG.info('视频弹题已提交选项 %s，等待页面反馈',''.join(chr(65+i) for i in selected))
                deadline=time.monotonic()+getattr(self.config,'quiz_feedback_timeout_ms',20000)/1000
                while True:
                    self.guard(handle_quiz=False)
                    if not root.is_visible():raise NeedsUser('提交后弹窗消失，未确认答对，请检查')
                    if correct():
                        progress['pending']=False;finish();return
                    fresh=(response_results==[False] or
                           (not response_results and root.evaluate('el=>el.__assistantFeedbackChanges>0')))
                    wrong=root.locator('#spanNot:visible, #spanNotBack:visible, #spanNotBackPoint:visible')
                    if (fresh and any(re.search(r'遗憾|答错|回答错误',text) for text in wrong.all_inner_texts())
                            and not root.locator('#videoquiz-submitting:visible').count()
                            and root.locator('#videoquiz-submit:visible').count()==1):
                        progress['pending']=False;progress['next']=index+1
                        break
                    if time.monotonic()>=deadline:raise NeedsUser('等待本次答题反馈超时，已暂停，不重复提交')
                    self.page.wait_for_timeout(50)
            finally:
                self.page.remove_listener('request',observe_request)
                self.page.remove_listener('response',observe_response)
                try:root.evaluate('el=>el.__assistantFeedbackObserver?.disconnect()')
                except PlaywrightError:pass
        raise NeedsUser('已依次尝试所有选项，仍未确认答对，请手动检查')

    def video_refs(self):
        refs=[]
        for frame in self.frames():
            videos=self.visible(frame.locator(self.config.video_selector))
            if len(videos)>1:
                raise NeedsUser('同一个 frame 中有多个可见视频，请检查 video_selector')
            if videos:refs.append((frame,videos[0]))
        return refs

    def validate_ref(self,ref):
        if not self.trusted_frame(ref[0]) or not self.visible_frame(ref[0]):
            raise NeedsUser('视频 frame 已离开允许的学习域或不再可见，停止操作')

    def interact(self,ref,locator,action):
        self.validate_ref(ref)
        element=locator.element_handle(timeout=self.config.action_timeout_ms)
        try:
            self.validate_ref(ref)
            # Pin this element's document; don't retarget a locator into a new origin.
            getattr(element,action)(timeout=self.config.action_timeout_ms)
        finally:element.dispose()

    def state(self,ref):
        self.validate_ref(ref)
        element=ref[1].element_handle(timeout=self.config.action_timeout_ms)
        try:
            self.validate_ref(ref)
            return element.evaluate('''v=>({time:v.currentTime,paused:v.paused,ended:v.ended,
                rate:v.playbackRate,ready:v.readyState,error:!!v.error})''')
        finally:element.dispose()

    def catalog_key(self):
        current=self.page.locator(self.config.current_selector)
        return current.get_attribute('id') if current.count()==1 else None

    def bind_video(self,ref):
        self.validate_ref(ref)
        if self.active_element:
            try:self.active_element.dispose()
            except PlaywrightError:pass
        self.active_frame=ref[0];self.active_url=ref[0].url
        self.active_element=ref[1].element_handle()
        self.catalog_owner=self.catalog_key()

    def different_video(self,ref):
        if ref[0] is not self.active_frame or ref[0].url!=self.active_url:return True
        if self.active_element is None:return True
        try:return not ref[1].evaluate('(current,previous)=>current===previous',self.active_element)
        except PlaywrightError:return True

    def sync_catalog(self,ref):
        self.validate_ref(ref)
        key=self.catalog_key()
        if self.active_frame is None:
            self.bind_video(ref);return ref
        if not self.catalog_owner or key==self.catalog_owner:
            if self.different_video(ref):self.bind_video(ref)
            return ref
        deadline=time.monotonic()+self.config.load_timeout_ms/1000
        while time.monotonic()<deadline:
            self.guard()
            for candidate in self.video_refs():
                if self.different_video(candidate):
                    self.completed_frames.clear();self.bind_video(candidate)
                    self.last_time=None;self.last_progress=time.monotonic()
                    return candidate
            self.page.wait_for_timeout(100)
        raise RetryableError('目录已经切换，但新播放器尚未替换旧视频，停止以避免跳过当前节')

    def wait_video(self):
        deadline=time.monotonic()+self.config.load_timeout_ms/1000
        while True:
            self.guard()
            refs=self.video_refs()
            if refs:
                current=next((r for r in refs if r[0] is self.active_frame),None)
                return current or next((r for r in refs if r[0] not in self.completed_frames),refs[0])
            if time.monotonic()>=deadline:
                raise RetryableError('等待嵌套视频超时，当前可能是文档、题目或播放器尚未加载，请检查后重试')
            self.page.wait_for_timeout(100)

    def ensure_speed(self,ref):
        target=getattr(self.config,'playback_rate',2)
        if self.state(ref)['rate']==target:return
        self.guard()
        frame,video=ref
        players=self.visible(frame.locator('.video-js'))
        self.interact(ref,players[0] if len(players)==1 else video,'hover')
        deadline=time.monotonic()+self.config.load_timeout_ms/1000
        while True:
            self.guard()
            buttons=self.visible(frame.locator('button.vjs-playback-rate'))
            if len(buttons)==1:break
            if time.monotonic()>=deadline:raise RetryableError('播放后仍未找到倍速菜单，将重试')
            self.page.wait_for_timeout(100)
        self.interact(ref,buttons[0],'hover')
        pattern=re.compile(r'^'+format(target,'g')+r'x(?:\s*,?\s*选择)?$',re.I)
        def choices():
            return self.visible(frame.locator('.vjs-playback-rate .vjs-menu-item').filter(has_text=pattern))
        if not choices():
            self.guard();self.interact(ref,buttons[0],'click')
        items=choices()
        if len(items)!=1:raise NeedsUser(f'播放器没有唯一可用的 {target}x 选项，请手动检查')
        self.guard();self.interact(ref,items[0],'click')
        deadline=time.monotonic()+self.config.action_timeout_ms/1000
        while self.state(ref)['rate']!=target:
            self.guard()
            if time.monotonic()>=deadline:raise RetryableError('点击倍速菜单后实际速度未改变，请检查播放器限制')
            self.page.wait_for_timeout(50)
        LOG.info('已通过播放器菜单设置为 %s 倍速',target)

    def play(self,ref):
        frame,video=ref
        for _ in range(2):
            self.guard()
            state=self.state(ref)
            if state['error']:raise RetryableError('视频加载错误，请检查网络或访问权限')
            if state['ended']:return
            if state['paused']:
                player=self.visible(frame.locator('.video-js'))
                surface=player[0] if len(player)==1 else video
                self.interact(ref,surface,'hover')
                deadline=time.monotonic()+self.config.action_timeout_ms/1000
                while True:
                    self.guard()
                    clicked=False
                    for locator in (frame.locator('.vjs-big-play-button'),frame.locator('.vjs-play-control'),
                            frame.get_by_role('button',name=re.compile(r'^(?:播放视频|播放|继续播放|Play|Play Video)$',re.I)),
                            frame.locator(self.config.play_selector)):
                        controls=[el for el in self.visible(locator) if el.is_enabled()]
                        if len(controls)==1:
                            self.guard()
                            self.interact(ref,controls[0],'click')
                            clicked=True
                            break
                    if clicked:break
                    if time.monotonic()>=deadline:raise RetryableError('未找到唯一可用的正常播放控件，请检查选择器')
                    self.page.wait_for_timeout(100)
            self.ensure_speed(ref)
            # Lazy players can have readyState=0 until the normal play button is clicked.
            start=self.state(ref)
            deadline=time.monotonic()+self.config.probe_seconds
            while time.monotonic()<deadline:
                self.page.wait_for_timeout(100)
                self.guard()
                now=self.state(ref)
                if now['rate']!=getattr(self.config,'playback_rate',2):
                    self.ensure_speed(ref);now=self.state(ref)
                if now['error']:raise RetryableError('视频播放出错，请检查网络或权限')
                if now['ended'] or (not now['paused'] and now['time']>start['time']+.05):
                    if self.active_frame is not frame or self.active_element is None:self.bind_video(ref)
                    self.last_time=now['time'];self.last_progress=time.monotonic()
                    LOG.info('已确认学习通视频时间实际前进，当前 %s 倍速',now['rate'])
                    return
        raise RetryableError('正常播放控件点击后视频时间仍未前进，已停止有限重试')

    def next_catalog(self,old_ref):
        self.guard()
        items=self.page.locator(self.config.catalog_selector)
        current=self.page.locator(self.config.current_selector)
        if current.count()!=1:raise NeedsUser('目录未找到唯一当前节，请检查 current_selector')
        old_id=current.get_attribute('id')
        handle=current.element_handle()
        index=next((i for i in range(items.count()) if items.nth(i).evaluate('(el,cur)=>el===cur',handle)),None)
        if index is None:raise NeedsUser('当前节不在目录候选中，请检查 catalog_selector')
        target=None
        for i in range(index+1,items.count()):
            item=items.nth(i)
            if re.search(r'测试|考试|测验|作业|讨论',item.inner_text()):continue
            if item.evaluate("el=>!!el.closest('.test-box,.exam,.work-item')"):continue
            target=item;break
        if target is None:raise NeedsUser('目录没有后续可尝试的视频节，可能已完成，请检查')
        controls=self.visible(target.locator(self.config.catalog_click_selector))
        if len(controls)!=1 or not controls[0].is_enabled():
            raise NeedsUser('下一节目录不可用，可能折叠或有前置限制，请手动处理')
        href=controls[0].get_attribute('href') or ''
        if assessment_url(href):raise NeedsUser('下一目录入口指向测试或作业，不自动打开')
        before=self.state(old_ref);old_frame=old_ref[0];old_url=old_frame.url
        self.guard();controls[0].click(timeout=self.config.action_timeout_ms)
        deadline=time.monotonic()+self.config.load_timeout_ms/1000
        while time.monotonic()<deadline:
            self.guard()
            active=self.page.locator(self.config.current_selector)
            if active.count()==1 and active.get_attribute('id')!=old_id:
                for ref in self.video_refs():
                    state=self.state(ref)
                    if not state['ended'] and (ref[0] is not old_frame or ref[0].url!=old_url or state['time']<before['time']):
                        self.completed_frames.clear();self.bind_video(ref)
                        self.last_time=None;self.last_progress=time.monotonic()
                        self.play(ref)
                        LOG.info('已从目录进入下一节并检查播放状态')
                        return
            self.page.wait_for_timeout(100)
        raise RetryableError('点击目录后未确认新视频，可能是文档、题目或前置限制，请检查后重试')

    def step(self):
        limit=getattr(self.config,'auto_retry_limit',5)
        for attempt in range(limit+1):
            try:
                return self._step_once()
            except RetryableError:
                if attempt>=limit:
                    LOG.warning('自动重试 %s 次仍失败，转入手动暂停菜单',limit)
                    raise
                LOG.warning('播放或页面异常，自动重试 %s/%s',attempt+1,limit)
                self.page.wait_for_timeout(getattr(self.config,'auto_retry_delay_seconds',2)*1000)
                self.halted=None

    def _step_once(self):
        if self.halted:raise NeedsUser(self.halted)
        try:
            ref=self.sync_catalog(self.wait_video())
            state=self.state(ref)
            if state['error']:raise RetryableError('视频加载错误，请检查网络或权限')
            if state['ended']:
                self.completed_frames.add(ref[0])
                remaining=[r for r in self.video_refs() if r[0] not in self.completed_frames]
                if remaining:
                    self.bind_video(remaining[0]);self.play(remaining[0])
                else:self.next_catalog(ref)
                return 'next'
            if state['paused']:
                self.play(ref)
            else:
                self.ensure_speed(ref)
            if not state['paused'] and (self.last_time is None or state['time']>self.last_time+.05 or ref[0] is not self.active_frame):
                self.last_time=state['time'];self.last_progress=time.monotonic();self.active_frame=ref[0]
            elif time.monotonic()-self.last_progress>=self.config.stall_seconds:
                raise RetryableError('视频时间持续没有前进，请检查网络、题目或验证提示')
            return 'playing'
        except NeedsUser as error:
            self.halted=str(error);raise
        except PlaywrightError:
            self.halted='学习通页面操作失败或超时，已暂停，请检查页面或刷新'
            raise RetryableError(self.halted) from None


def choose_page(context,config):
    pages=[p for p in context.pages if not p.is_closed() and allowed_learning_url(p.url,config)]
    if not pages and any(getattr(p,'_chaoxing_crashed',False) for p in context.pages):
        raise NeedsUser('Edge 页面进程已崩溃，请退出本实例，使用兼容启动.cmd；不是课程未打开')
    candidates=[]
    for page in pages:
        probe=ChaoxingAssistant(page,config)
        if probe.video_refs():candidates.append(page)
    if len(candidates)==1:return candidates[0]
    if not candidates and len(pages)==1:return pages[0]
    raise NeedsUser(f'学习通候选页面 {len(pages)} 个、含视频页面 {len(candidates)} 个，请保留一个课程页后重试')


def run_session(context,config,destination,config_path=None,read=input,initial_navigation=True):
    page=context.pages[0] if context.pages else None
    assistant=None;previous=None;action='open' if initial_navigation else None;ready=False
    while True:
        try:
            if assistant is None and config_path:
                try:config=ChaoxingConfig.load(config_path)
                except (ValueError,TypeError,OSError):raise NeedsUser('配置文件读取失败，请修正后重试') from None
            if action:
                if page is None or page.is_closed():page=context.new_page()
                if action=='refresh' and allowed_learning_url(page.url,config):
                    page.reload(wait_until='domcontentloaded',timeout=config.load_timeout_ms)
                else:page.goto(destination,wait_until='domcontentloaded',timeout=config.load_timeout_ms)
                action=None
            if not ready:
                print('请在学习通专用 Edge 中完成登录，进入课程视频页。')
                read_with_browser_events(context,'准备好后按 Enter 开始。Ctrl+C 暂停。',read=read)
                ready=True
            if assistant is None:
                page=choose_page(context,config);assistant=ChaoxingAssistant(page,config)
                if previous is not None and previous.page is page:
                    for name in ('active_frame','active_element','active_url','catalog_owner','quiz_attempts'):
                        setattr(assistant,name,getattr(previous,name))
                    assistant.completed_frames=set(previous.completed_frames)
                    previous.active_element=None
                previous=None
                LOG.info('开始学习通视频辅助播放，只在自然结束后继续')
            assistant.step();page.wait_for_timeout(config.poll_seconds*1000)
        except (NeedsUser,PlaywrightError,KeyboardInterrupt) as error:
            LOG.warning(str(error) if isinstance(error,NeedsUser) else '用户暂停或页面操作失败，请检查后重试')
            if assistant is not None:previous=assistant
            assistant=None;ready=True
            while True:
                try:command=read_with_browser_events(context,'已暂停，浏览器保留。Enter 重试 | r 刷新后重试 | q 退出：',read=read).strip().lower()
                except (EOFError,KeyboardInterrupt):return 0
                if command=='q':return 0
                if command in ('','r'):
                    action='refresh' if command=='r' else action;break
                print('请输入 r、q，或直接按 Enter 重试。')


def browser_launch_options(compatibility=False):
    options=dict(channel='msedge',headless=False,no_viewport=True,args=['--start-maximized'])
    profile=RUNTIME/('profile-compat' if compatibility else 'profile')
    if compatibility:
        options['chromium_sandbox']=True
        options['args']+=['--disable-gpu','--disable-extensions']
    return profile,options


def monitor_browser_crashes(context):
    def watch(page):
        def crashed(*_):
            page._chaoxing_crashed=True
            LOG.error('Edge 页面进程崩溃，可能显示 STATUS_ACCESS_VIOLATION。请使用兼容启动.cmd；不要反复按 Enter')
        page.on('crash',crashed)
    context.on('page',watch)
    for page in context.pages:watch(page)


def main():
    parser=argparse.ArgumentParser(description='学习通网页版视频辅助播放')
    parser.add_argument('--url',help='课程视频页 HTTPS 地址')
    parser.add_argument('--config',type=Path,help='学习通专用 JSON 配置')
    parser.add_argument('--browser-compat',action='store_true',help='Edge 兼容启动：独立会话、启用沙箱、关闭 GPU 加速')
    args=parser.parse_args()
    try:
        config=ChaoxingConfig.load(args.config)
        private=RUNTIME/'course-url.txt'
        destination=args.url or (private.read_text(encoding='utf-8-sig').strip() if private.exists() else 'https://i.chaoxing.com/')
        if destination!='https://i.chaoxing.com/' and not allowed_learning_url(destination,config):raise ValueError()
    except (ValueError,TypeError,OSError):
        print('课程地址或配置无效，请检查；不要将个人 URL 参数公开。');return 2
    RUNTIME.mkdir(parents=True,exist_ok=True)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.StreamHandler(),logging.FileHandler(RUNTIME/'assistant.log',encoding='utf-8')])
    with sync_playwright() as p:
        context=None
        try:
            profile,options=browser_launch_options(args.browser_compat)
            if args.browser_compat:LOG.info('使用 Edge 兼容模式，首次需在新的专用会话登录')
            context=p.chromium.launch_persistent_context(str(profile),**options)
            monitor_browser_crashes(context)
            return run_session(context,config,destination,config_path=args.config)
        except PlaywrightError:
            LOG.warning('Edge 启动或页面进程失败。请确认安装了最新版 Microsoft Edge，并关闭重复实例；可尝试兼容启动.cmd');return 1
        finally:
            if context:
                try:context.close()
                except PlaywrightError:pass


if __name__=='__main__':raise SystemExit(main())
