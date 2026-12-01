# AbleSci Paper Manager

本地运行的科研通论文求助与 PDF 管理控制台，使用 Python、FastAPI、Playwright 和原生 JavaScript。

## 功能

- 多账号独立 Chromium 配置与扫码登录。
- 单账号及批量签到，积分检测与低积分保护。
- 按账号登记论文题目、链接或 DOI，暂停/恢复队列。
- 答复检测、网站下载页处理、PDF 本地预览。
- 核对后采纳文件，定时同步科研通结单状态。

## 安装与启动

需要 Python 3.10+。

```powershell
cd ablesci-paper-manager
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe app.py
```

打开 http://127.0.0.1:8000/ 。保持服务进程运行。重启后提交队列默认暂停。

## 使用

1. 输入自定义账号名称并添加账号，通过独立浏览器扫码登录。
2. 检测积分，选择发布账号，填写论文题目及链接或 DOI。
3. 将任务加入队列，再启动队列或执行单条任务。
4. 定时检测答复并下载 PDF。普通线路较慢时耐心等待。
5. 点击预览，核对论文题目、DOI、正文后采纳文件；网站确认完结后显示已完成。

所有网站 URL 和 DOM 选择器集中在 app.py 顶部 SELECTORS。网站变化时需要根据实际 DOM 调整。通用最低积分不代表所有数据库的实际悬赏要求；以网站反馈为准。Cookie 有效期由科研通决定，失效时需重新扫码。

## 本地数据与隐私

首次运行会在本机创建 state.json、profiles/、downloads/ 和 debug/。这些文件包含账号记录、登录态、论文文件或调试信息，已通过 .gitignore 排除；请勿上传或共享。

本仓库仅包含源代码和通用说明，不含账号、任务、PDF、截图、日志或登录 Cookie。服务默认只监听 127.0.0.1；不要直接暴露到公网。下载文件仅按网站规则和授权用于个人研究；不绕过登录、验证码或访问控制。

## 技术栈

FastAPI / Uvicorn / Playwright Chromium / HTML / Tailwind CSS / JavaScript。页面基础样式可离线显示，Tailwind CDN 需要网络。
