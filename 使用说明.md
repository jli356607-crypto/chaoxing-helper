# 学习通视频辅助播放

一个 Windows 小工具：用 Python + Playwright 打开独立的 Edge 浏览器，登录学习通（超星）网页版后，通过播放器自带菜单选择 2 倍速实际播放课程视频，播完自动切换到下一节。

它不修改播放时间、不刷进度、不调用学习记录接口，就是替你守着播放器点「下一集」。

## 功能

- 自动选 2 倍速（播放器菜单必须有 2x；没有就暂停，不绕过限制）
- 视频自然播完后按目录顺序进入下一节，同一节多个视频逐个播
- 自动处理视频内弹题：单选、判断、多选都会逐个尝试提交，答对后继续学习
- 自动关闭「我知道了」类提醒；临时故障自动重试最多 5 次
- 登录状态保存在本地 `.runtime/chaoxing/profile`，下次启动复用，和你平时用的 Edge 互不干扰
- 浏览器崩溃（STATUS_ACCESS_VIOLATION）时有兼容启动模式

## 环境要求

- Windows 电脑
- Microsoft Edge
- Python 3.10 或更高版本（安装时勾选 **Add Python to PATH**）
- 首次安装依赖需要联网

## 使用方法

1. 把压缩包完整解压到普通文件夹，不要直接在压缩包里运行，也不要只复制 cmd 文件。
2. 第一次使用双击 `install.cmd` 安装依赖。
3. 双击 `start-chaoxing.cmd`，在它新打开的 Edge 里登录自己的学习通账号，打开课程视频页。
4. 回到黑色命令行窗口按 **Enter** 开始。

运行中保持电脑唤醒，不要同时启动多个实例。

暂停时：按 Enter 重试；输入 `r` 再按 Enter 刷新重试；输入 `q` 再按 Enter 退出。`Ctrl+C` 暂停。

页面显示 STATUS_ACCESS_VIOLATION 时，退出后双击 `兼容启动.cmd`（新会话、关 GPU 加速，首次需重新登录）。

## 注意事项

- 登录、验证码、权限、授权协议、未知题型、作业考试、答题结果不明时，脚本会停下来等你自己处理。
- `.runtime` 文件夹包含你的登录资料，不要转发给别人；分享时请用原始压缩包。
- 不同学校或课程结构可能需要适配。
- 本工具仅供个人学习辅助使用，使用后果自负，请遵守学校和平台规定。

## 配置（可选）

需要调整选择器时，把 `chaoxing.config.example.json` 复制为 `chaoxing.config.json` 再编辑，启动入口会自动读取。也可以命令行指定课程地址：

```powershell
.\.venv\Scripts\python.exe chaoxing_assistant.py --url "https://mooc1.chaoxing.com/mycourse/studentstudy?自己的课程参数"
```

## 技术说明

- 主程序 `chaoxing_assistant.py` + 公共模块 `course_assistant.py`（Python），依赖 `playwright>=1.51,<2`
- 只操作学习通 HTTPS 学习域
- 日志在 `.runtime/chaoxing/assistant.log`，不记录课程地址、cookies、密码或题目
