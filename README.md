# ManageBac-packer

- 整合 ManageBac 与希悦校园数据的 Windows 桌面小组件，面向国际部 / 国际学校学生。
- 如有问题，欢迎在 GitHub Issues 反馈。
- 如需 iOS 版本，见 [CampusDesk](https://github.com/xuanqiwang645/CampusDesk)

---

## 面向环境

| 项目 | 要求 |
|---|---|
| 操作系统 | Windows 10 / 11（x64） |
| 运行时 | WebView2 Runtime（Win11 与较新 Win10 已预装） |
| 账号 | 本人的 ManageBac 账号；希悦账号可选；Teams 需登录一次 |

不需要安装 Python，无需指定 Edge 或 Chrome。网页跟随 Windows 默认浏览器。

### 网页与登录

- 「打开原网页」、课程资料、Teams 网页版、帖子原件、EC 原 PDF 和帮助链接使用系统默认浏览器。更换默认应用后，下次打开立即生效。
- 组件登录与同步默认使用内置窗口。首次使用 Teams 时，点左栏「登录」，完成后返回组件。只想查看网站时点「网页版」。
- 登录环境与日常浏览器相互独立。若学校要求在独立浏览器中完成登录，或需要继续使用升级前的登录配置，可在「设置 → 组件登录与同步」中选择对应的兼容浏览器。更换登录环境可能需要重新登录，不改变网页打开方式。

---

## 快速开始

### 用打包好的 exe

双击 `ManageBac-packer.exe`。首次启动时先选择成绩统计方式，再填学校网址、账号、密码。以后可以在「设置」里的「成绩统计方式」更改。

- 「A 统计」显示总评为 A 的科目数、占全部课程的比例和各科作业获 A 的情况。可以按字母等级筛选课程。只有百分数的课程不会被推算为 A。
- 「4.0 制换算」优先用各科总评百分数逐门换算，仅有字母总评时按等级换算，再等权平均。我们学校不给4.0制GPA，仅供参考观看。

下载的文件会自动保存到桌面的「ManageBac 资料」。在「资料」页或「设置」里点「打开下载文件夹」即可查看。

- 「资料」直接放进对应课程的文件夹，保留原有文件夹层级。
- 「作业」按作业归档，卡片和详情下载的附件存入同一个作业文件夹。
- 「Teams 附件」集中存放从频道下载的文件。

### 从源码运行

需要 Python 3.11 以上。

```bash
pip install pywebview beautifulsoup4 websocket-client pypdf

copy credentials.example.json credentials.json
# 编辑 credentials.json，填入学校网址与账号

python widget.py
```

### 重新打包

```bash
pip install pyinstaller
pyinstaller build.spec --noconfirm
# 产物：dist/ManageBac-packer.exe
```

---

## 目录结构

```
.
├── widget.py              桌面窗口入口（启动这里）
├── warmup.py              预热入口（开机后台跑，命令行用）
├── build.spec             PyInstaller 打包配置
│
├── app/                   主要逻辑
├── web/                   界面
├── docs/                  技术文档
│
├── check_ui.py            界面语法检查
├── make_preview.py        生成带模拟数据的预览页
├── split_files.py         把 index.html 拆成 css / js
│
├── cold_start_check.py    冷启动自查
├── status.py              查看当前状态
├── status_all.py          查看全部状态
│
├── connect.py             手动登录 ManageBac
├── schedule_setup.py      设置课表登录
├── schedule_login.py      课表登录（侦察用）
├── auto_login.py          手动触发自动登录
│
├── make_startup.py        安装/卸载开机预热
│   （mb_warmup_launch.vbs 开机预热启动器由它在安装时生成，不入库）
├── stress_start.py        反复启动测试
│
├── diag_detail_speed.py   详情页耗时诊断
├── probe_attachments.py   附件结构侦察
├── probe_dates.py         日期解析侦察
├── probe_files2.py        资料目录侦察
│
├── test_*.py              各项自测
│
├── credentials.example.json   凭据模板
├── pyproject.toml             项目配置
└── uv.lock                    依赖锁定
```

---

## 功能与对应文件

### 数据获取

| 功能 | 文件 |
|---|---|
| HTTP 会话、Cookie、登录、限速处理 | `app/httpclient.py` |
| 解析 ManageBac 页面 | `app/scraper.py` |
| 抓取流程调度 | `app/pipeline.py` |
| 数据模型 | `app/models.py` |
| 任务详情（附件 / 老师要求 / 成绩） | `app/taskdetail.py` |
| 单实例锁 | `app/lock.py` |
| 本地缓存与成绩历史 | `app/store.py` |

### 课表

| 功能 | 文件 |
|---|---|
| 课表抓取（含节次时间表） | `app/schedule.py` |
| 课表界面、空档填充、自编课表 | `web/app.js` |

### GPA

| 功能 | 文件 |
|---|---|
| 成绩解析与换算表 | `app/gpa.py` |
| 汇总计算 | `app/scraper.py` 的 `summarize_courses()` |
| GPA 页面渲染 | `web/app.js` 的 `renderGpaPage()` |

### Teams / EC

Teams 频道里的消息与附件。EC（English Corner）是频道里每天发的消息和 PDF，
同步后消息正文与 PDF 文字都会存在本机，可用搜索框全文查。

| 功能 | 文件 |
|---|---|
| 消息分类、链接校验、PDF 文字提取 | `app/teams.py` |
| 读 Teams 页面（含往回翻历史） | `app/teams_reader.py` |
| 浏览器调试协议客户端 | `app/cdp.py` |
| 系统网页跳转与内置登录会话 | `app/system_browser.py`、`app/embedded_reader.py` |
| 面板界面 | `web/app.js` 的 `tmRender()` / `bindTeams()` |

组件在独立的登录环境中读取 Teams 频道。不需要填写令牌，不读取日常浏览器的登录资料。

### 登录态维护

| 功能 | 文件 |
|---|---|
| 自动续期、退避、防锁号 | `app/autologin.py` |
| 预热（打开即有内容） | `app/warmup.py` |
| 开机启动安装 | `make_startup.py` |

### 资料网盘与下载

| 功能 | 文件 |
|---|---|
| 课程资料浏览（纯 HTTP） | `app/files.py` |
| 文件下载 | `app/download.py` |

### 其他功能

| 功能 | 文件 |
|---|---|
| 晚报（每个工作日晚 9 点） | `app/digest.py` |
| 详情页预取 | `app/prefetch.py` |
| 链接安全校验 | `app/safelink.py` |
| 手动完成标记 | `app/manual_done.py` |
| 数据备份导出/导入 | `app/backup.py` |

### 界面

| 功能 | 文件 |
|---|---|
| 页面骨架、SVG 图标库 | `web/index.html` |
| 样式（含外观设置的三项变量） | `web/app.css` |
| 全部前端逻辑 | `web/app.js` |

### 配置

| 功能 | 文件 |
|---|---|
| 路径、凭据读取、刷新间隔等 | `app/config.py` |
| 站点地址与账号 | `credentials.json`（需自己创建） |

---

## 开发时的注意事项

### 改界面之后必须跑检查

```bash
python check_ui.py
```

它会把内联脚本交给 Edge 无头模式执行，能发现语法错误。
界面脚本出错会导致白屏，且不易定位。

### 用预览页调试

```bash
python make_preview.py
```

生成 `_preview.html`，注入了模拟数据，可以直接用浏览器打开。
比反复启动桌面窗口快。

### 不要用正则批量改 web/ 下的文件

早期用正则替换改 `index.html`，把大段代码吃掉了。
现在文件已拆分成 html / css / js 三份，用编辑器的精确替换修改。

如果确实要做大段改动，建议写临时 Python 脚本按行号操作。

### 控制台编码

Windows 控制台默认 GBK，脚本里输出中文需要：

```python
sys.stdout.reconfigure(encoding="utf-8")
```

---

## 已知限制

- 仅支持 ManageBac、希悦校园与 Teams 三个站点，解析逻辑与它们绑定
- Teams 读取依赖页面结构，页面改版可能导致读不到
- Teams 只能翻到它自己愿意加载的位置，不保证完整历史
- PDF 走文字层提取，扫描件需要 OCR，目前不支持
- 部分课程类型或页面布局可能导致解析失败

---

## 许可证

MIT License。

第三方依赖：pywebview（BSD 3-Clause）、BeautifulSoup4（MIT）、
websocket-client（Apache 2.0）、pypdf（BSD 3-Clause）、
PyInstaller（GPL 2.0 + 例外条款）。

### 特别鸣谢

- @xuanqiwang645 提供的界面与交互技术支持
- @hs89n5km86-coder 提供灵感、建议与支持
- Teams 读取思路参考了 [teams-web-chat-exporter](https://github.com/gediz/teams-web-chat-exporter)
  与 [teams-api](https://github.com/Maxim-Mazurok/teams-api)

---

## 第三方组件

- **KLineChart v10.0.3**（`web/vendor/klinecharts.min.js`）
  Copyright (c) 2019 lihu · Apache License 2.0
  用于「成绩走势」的蜡烛图绘制。许可证见 https://www.apache.org/licenses/LICENSE-2.0
