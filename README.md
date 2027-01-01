# computer-use

给 Claude Desktop 第三方模型模式使用的本地桌面 MCP。Claude 当前选中的模型负责决策，`computer` 在本机读取控件、识别局部画面、复核鼠标位置并执行动作。Windows 直接模式提供 11 个工具，分别为 `observe`、`act`、`vision`、`gesture`、`windows`、`switch_app`、`browse`、`excel`、`save_as`、`drag_file` 和 `submit_once`。无需再配置一个模型或复制 Claude 的密钥。

[观看 5 秒动效演示](docs/overlay.mp4) · [在本机运行只读演示](#预览与测试)

[![橙色呼吸边框、顶部状态条、目标高亮和点击波纹](docs/overlay.png)](docs/overlay.mp4)

预览使用合成任务列表和应用实际使用的渲染代码。真实桌面上保留系统光标，叠加柔光。Windows 使用透明、置顶、不抢焦点的独立图层。边缘仅绘制四条窄带，按当前屏幕的实际位置和 DPI 定位，支持左侧副屏、负坐标和混合缩放。

[与官方 Computer Use 的逐项对照](docs/computer-use-coverage.md) · [功能覆盖、验收范围与差距](docs/coverage-audit.md)

## 在 Mac 接入 Claude-3p

macOS 提供 `observe`、`act`、`vision`、`request_access`、`switch_app` 五个直接工具。下文的 `windows`、`gesture`、`browse`、`excel`、`save_as`、`drag_file` 和 `submit_once` 是 Windows 入口。Mac 可以在前台通过 `act` 操作已有控件和可核验的文字目标。

1. 在 Claude 中完成第三方模型设置，正常退出。把项目保存在长期目录，从该目录运行 `bash install-macos.sh --mac-app --install-skill`。需要 Apple 命令行开发工具，以及 uv 或可用的 python3 和 pip。没有 uv 时，安装器从当前 pip 包源下载固定版本的 uv 到项目的 `.computer-use`。默认由 uv 选择 Python 3.13，按 `uv.lock` 建环境。只测试用 `bash install-macos.sh --no-register`。
2. 安装器用合成文字检查 RapidOCR，通过标准输入输出启动服务并核对技能、权限预检、工具列表和等待。安装进程有辅助功能权限时，还会读取一次前台控件树。通过后备份并合并 `~/Library/Application Support/Claude-3p/claude_desktop_config.json`。配置只写入本地启动命令和参数，原来的服务和偏好会保留。不要把配置或备份上传到仓库。
3. MCP 服务名为 `computer`。Claude Desktop 20.3155.1 保留了内置服务名 `computer-use`。本项目用同名技能和 [Mac 操作说明](src/skills/computer-use/macos.md) 匹配 Computer Use、看屏幕、点击和输入等请求。服务会在握手时下发说明。`--install-skill` 另将技能安装到 `~/.claude/skills/computer-use/SKILL.md`，供本地 Code 会话识别。安装器可以更新本仓库 `6201192` 中未改动的 Mac 技能。其他同名不同内容的文件仍会保留并停止安装。省略该参数只注册服务。
4. 启动 Claude，打开本地新会话，检查连接器 **Computer**。可以输入“请用 Computer Use 等待 0.2 秒，只检查本机权限，不查看屏幕”。在 `.computer-use/audit.jsonl` 核对等待时长和结果。在 `~/Library/Logs/Claude-3p/main.log` 查找 `Connected to computer (5 tools)`，在同目录的 `mcp-server-computer.log` 查看权限预检。工具选择受当前模型、工具开关和权限影响。
5. `--mac-app` 在 `.computer-use/Computer Use for Claude.app` 创建本机专用入口。它只运行本项目的 MCP 服务，不接受命令行参数。使用本机临时签名，保留原安装目录和虚拟环境。重新编译或迁移后需复查系统授权。只在信任本地源码和依赖的前提下授权。
6. 在“系统设置 → 隐私与安全性”中用加号选择该应用，按 Command+Shift+G 可粘贴安装器输出的完整应用路径。辅助功能用于读取和操作控件，屏幕与系统音频录制用于截图和 OCR，输入监控用于监听停止键。重启 Claude 后调用 `request_access` 复查。无参数时它只报告当前进程的预检结果。用户同意后，可按需用 `request_access(prompt="accessibility")`、`request_access(prompt="screen_recording")` 或 `request_access(prompt="input_monitoring")` 请求单项缺失的权限。系统决定是否弹窗，用户在系统界面授权。终端、Claude 和本地工具的权限可能不同。
7. 省略 `--mac-app` 时会直接启动虚拟环境中的 Python。部分 Claude 版本会让系统把权限归到独立进程，单独打开 Claude 的开关仍可能无法操作。可以在同一目录重跑带 `--mac-app` 的安装命令，迁移本项目的旧注册。避免把桌面权限授予通用 Python 解释器。

`observe(mode="tree")` 可在不截屏的情况下读取前台控件。`vision` 只采集前台窗口所在的可见区域，可能包含前方遮挡物，所选模型会收到图片。用 `window` 限制窗口标题，使用 `region` 缩小范围。Mac 桌面坐标按逻辑点计，带图号的局部放大按返回图像的像素计。每次操作前确认目标和焦点。没有暴露可用控件的应用可能无法输入。特定应用的标题、接收人和送达状态需要另行核对。

### 从 Claude 切换到已打开的 Mac 窗口

在 Claude 中发指令时，前台窗口通常仍是 Claude。仅给 `observe` 或 `act` 传 `window` 会检查标题，不能激活其他应用。先用 `switch_app` 选中已运行的应用及文稿，再观察和输入。系统自带的文本编辑使用 `com.apple.TextEdit`。下例中的 `Untitled` 需要换成实际完整窗口标题。

```python
switch_app(bundle_id="com.apple.TextEdit", title="Untitled")
observe(mode="tree", window="Untitled")
```

只有一个窗口时可以省略 `title`。工具不会启动应用、模拟切换快捷键或向模型列出全部窗口。应用和窗口须唯一。窗口最小化、有模态对话框或无法核对前台身份时停止。切换时旧控件、落点和截图编号过期。即使窗口同名，也不能用原编号跨窗口输入。用 `switch_app(bundle_id="")` 可以解除绑定，再重新观察。

在 Claude 新会话里可以直接说“请切到已打开的文本编辑，只在名为 Untitled 的空白文稿中逐字输入『你好，Mac。』，核对后保留打开，不保存”。这段指令不指定工具名称。先确认真实目标窗口和当前焦点。切换结果中的 `empty=True` 表示系统报告当前文本区为空，缺少该标记时不能由控件树省略正文推断空白。核对授权卡片上的参数后再允许本次操作。若点击授权后焦点改变，应重新核实目标，避免盲目重放。

逐字输入只需一次 `type` 调用。把整段文字传给工具，由本机控制字间停顿。每次写入后旧编号失效。需要继续输入时，先确认已有内容，再取得新的编号。

在 Apple Silicon、macOS 26.6.2、Claude Desktop 20.12914.0 的第三方模型本地新会话中，用不含工具名的中文请求实测了已打开的空白文稿。最终一轮由模型依次选择 `request_access`、`switch_app`、`observe`、`act`、`observe`，每张授权卡片仅允许一次。一次 `type` 在本地完成 13 步，字段回读通过。另从文本编辑核对含中英文、空格、数字、标点和表情的整句只出现一次。文稿未保存。此次验证了自动选择工具和实际输入，未测试无人值守授权。

这次修复了系统辅助功能查询返回 `-25204` 时备用接口仍指向前一应用的问题。显式选中应用后，后端会直接向该应用复核前台状态、进程和窗口。自动测试共 668 项通过，15 项 Windows 专项在 Mac 跳过。

### Mac 的鼠标轨迹与打字节奏

默认启用 `agent.macos_pacing`。移动鼠标、滚动前定位和有可用边界的原生点击会沿轻微弯曲的路径加速再减速。提示光圈跟随真实系统光标。移动期间检查停止信号、焦点、窗口位置和光标位置。按下前重新确认落点与控件。比对悬停位置时优先使用已确认窗口的局部画面，避免误把高亮动画识别为控件变化。

需要逐步显示文字时使用 `act(kind="type", target="已聚焦的输入框", text="你好，Mac。")`。原生选区插入与 Quartz 键盘事件都按组合字符处理文字，遇到空格和标点会停顿。长文本自动分组，计划停顿合计最多 10 秒，实际时间还包括系统调用。焦点改变或中止后先核对输入内容，不自动重发。需要一次替换整个字段时使用 `set_value`。可在本地 `config.json` 的 `agent` 对象把 `macos_pacing` 设为 `false` 后重启 Claude，恢复直接移动和快速输入。

### Mac 实机复测

在 Claude 注册的项目目录运行以下命令。它先核对第三方配置中 `computer` 的命令和参数与本目录的专用应用完全一致，再通过 MCP 启动该应用。无需模型请求。测试只操作随机标题的独立 AppKit 窗口。运行期间会真的点击、输入、按快捷键和取图，请让测试窗口保持前台。

```bash
.venv/bin/python -m examples.macos_smoke --live --registered --measure
```

`--measure` 要求开启默认节奏。测试窗口分别记录原生文本变化、键盘事件与窗口内的光标位置，并主动切换焦点来测试中断。输出的 `SAMPLES` 只包含相对毫秒、示例文本长度和窗口内的逻辑坐标。鼠标起点到第一个变化点之间还包括前一次悬停的检查时间。测试独立构建时把 `--registered` 换成 `--mac-app`，两者均省略时测试 Python 入口。省略 `--measure` 可运行基础检查。

本次在 Apple Silicon、macOS 26.6.2 上用已注册的应用连续通过两轮测量，提示层保持开启。两轮都记录到 22 个不同位置、11 次原生文字变化和 8 次键盘输入。全选后验证了选区长度，主动失焦后输入停止，错误窗口未发生额外点击。其他应用的自绘控件仍需单独测试。自动测试用 `uv sync --locked --extra dev --inexact` 后运行 `.venv/bin/python -m pytest -q -rs`。另见[上一版基础实测记录](docs/macos-validation.md)。

卸载时先正常退出 Claude，仅删除上述配置中的 `mcpServers.computer`。如果使用了 `--install-skill`，确认个人技能仍是本项目版本后再移除它。保留其他配置和技能。

## 在 Windows 接入 Claude-3p

在 Windows 11 x64 上先打开一次 Claude，完成第三方模型配置并正常退出。将仓库放在长期保留的目录，在项目根目录用 PowerShell 运行以下命令。

```powershell
powershell.exe -NoProfile -File .\install.ps1
```

1. 安装器优先复用可用的 uv。缺少时下载指定版本的 Windows x64 包，校验 SHA-256 后放入项目的 `.computer-use/tools`。uv 按需获取 Python 3.12，并根据 `uv.lock` 建立项目环境 `.venv`。首次安装需要网络。
2. 依赖含 RapidOCR 和本地模型权重。安装器会对合成文字做识别测试，再从另一个工作目录启动 MCP，核对握手、工具列表、只读观察和短暂等待。自检使用本机算力，不向模型发送内容。
3. 对已有的 `%LOCALAPPDATA%\Claude-3p\claude_desktop_config.json` 创建带时间戳的备份，合并 `mcpServers.computer`，保留其他服务和偏好。重复安装同一条目无需重复备份。项目路径变更后需要重新注册。
4. 重新打开 Claude，创建新会话，在连接器列表确认 **Computer**。可向当前模型发送“只调用 computer 的 act 等待 0.2 秒，不读取屏幕，成功后回复 WAIT_OK”。审计中应有 `kind=wait`、`seconds=0.2` 和 `ok=true`。

MCP 注册名为 `computer`，便携 Skill 名为 `computer-use`。按 [Claude 的命名方式](https://code.claude.com/docs/en/mcp)，完整调用名形如 `mcp__computer__vision`。安装时自动迁移本项目同一路径的 `local_desktop`、`computer-use`、`computer use` 条目，保留其他服务。诊断时在 Claude-3p 的 `logs/main.log` 查看 `Connected to computer (11 tools)`，并确认新会话里实际出现工具调用。

只安装和测试可用 `.\install.ps1 -NoRegister`。指定其他配置文件可用 `.\install.ps1 -Config <绝对路径>`。备份位于原文件旁边，可能含有其他服务的敏感配置，请妥善保管。卸载时正常退出 Claude，只移除 `mcpServers.computer` 后再启动。整份恢复旧备份可能覆盖之后的配置修改。

## 看图、拖拽和后台窗口

能从控件读到的信息先用 `observe`。只关心画面有无改变时用 `mode="pixels"`。定位单个文字用局部 OCR，定位已有图标用模板。需要理解颜色、空间关系或画布内容时，让支持看图的模型调用 `vision`。这些能力共用同一套桌面坐标映射，无需再部署一个视觉模型。

| 步骤 | 工具和参数示例 | 坐标和结果 |
| --- | --- | --- |
| 切换并取图 | `vision(focus="已有窗口的准确标题或 w 编号")` | 一次调用完成切换、绑定、窗口身份复核和取图。不可与 `frame`、`window`、`display=true` 同用 |
| 取窗口图 | `vision(window="标题片段", max_side=960)` | PNG 和图号。最长边最多 960 像素。默认只取前台窗口 |
| 放大 | `vision(frame="图号", region=[30,50,300,200], grid=true)` | 区域以刚返回的图像为准。可选网格提供刻度及色块提示 |
| 连续拖动 | `gesture(action="drag", frame="新图号", points=[[20,40],[120,40],[20,140],[120,140]], duration=0.8)` | 同一次按下经过所有转折点，最后松开。坐标用新图像的像素 |
| 调节滑块 | `gesture(action="drag", frame="局部图号", track_fraction=0.7)` | 仅在局部图识别到唯一轨道后可用，输入前再次核对手柄与轨道 |
| 查询后台 | `windows(mode="list", query="标题片段")` 后用 `windows(mode="locate", title="返回的窗口编号", query="精确文字", region=[0,0,500,300])` | 后台区域用窗口千分比，返回匹配个数和桌面中心点。切到前台后再定位一次 |

- 图号只对最近一次取图有效，120 秒后过期。目标窗口移动、显示器或 DPI 变化后重新取图。省略图号的 `vision` 区域和 `gesture` 点位按桌面物理像素解释，允许副屏使用负坐标。
- `gesture` 支持四向滚动、修饰键、右键、中键、双击、三击、长按与重复按键。查看后需要收起右键菜单，可显式传 `dismiss_after=秒数`。仅在原进程、窗口和同一个可见菜单均已核实时发送一次 Esc，最长等待 20 秒。中键单击后移动指针可以触发支持此功能的应用自动滚动。单独的中键按住移动可用 `middle_click` 传多个路径点。拆分拖动用 `down`、`move`、`up`，30 秒超时释放。跨窗口拖放用一次 `drag` 并指定 `drop_window`。用 Esc 中断。拖动返回的像素变化只能提示是否有响应，画图要看笔迹，滑块要读数值，拖放要检查目标内容。
- `windows` 的 `read`、`invoke`、`set_value` 使用原生控件接口。系统不提供控件时先切换已有窗口。后台识别优先通过 Windows 图形捕获取得指定窗口，不能保证最小化、受保护或无响应的窗口可读。
- 可在 `safety.apps` 按程序文件名配置 `deny`、`read`、`control`、`drop` 或 `ask`。例如 `{"*":"ask","example.exe":"read"}`。默认无规则。`drop` 允许读取和带标题复核的文件拖放，默认禁止向该应用发键鼠输入。可选 `safety.drop_targets` 按进程文件名指定唯一允许的目标文字，只允许在其附近单击并在松手前复核标题。目标程序可能在接收文件时自行上传或提交，只在确认应用行为和用户授权时使用。临时授权按进程和操作区分，空闲 120 分钟或累计 1440 分钟失效。配置应用规则时禁用整屏取图。范围详见[能力对照](docs/computer-use-coverage.md)。

### 指针跨调用复核

模型先移动鼠标、观察悬停效果，再决定是否点击时，可把动作拆成两次调用。第一次用 `gesture(action="move",frame="图号",points=[[x,y]])` 或 `act(kind="move",target="名称")`。第二次原位按下用 `gesture(action="click")`。也可通过 `observe(mode="cursor")` 获取系统位置并尝试核验当前落点。出现 `unverified target` 时需要重新定位。

- 移动结束并稳定后，记录预期桌面像素、前台窗口及进程、屏幕与 DPI、鼠标下的控件、键盘焦点和可见性。开启本地视觉时，从窗口合成画面中裁出指针附近至多 97 × 57 像素作比较，避免混入系统光标和悬浮图层。比较允许轻微悬停色差和窄插入符闪烁。落点记录只在本次 MCP 进程内存中保留。
- 读取结果和等待会保留落点。下次操作在输入前复核。原位点击还会在第一次按下时复核，连击每次按下前都检查指针、前台和命中窗口。人工移动指针后又回到原位，Windows 输入钩子仍会将旧落点标为无效。不记录人工按键内容。
- 复核未通过时，不把鼠标强行移回、不重复点击。按用户意图重新观察并移动。显式切换窗口、开始新任务或重连后需建立新的落点。无坐标按下须有已核验的落点。窗口未暴露 UIA 控件时，系统命中测试和局部图像可提供补充证据。底层检查无法排除所有瞬时变化，不能由坐标推断提交已生效。

- 当目标在原窗口内发生位移，本机会在附近查找唯一的高相似区域。若能确认窗口和焦点条件，工具可能在拦截信息中附带一个候选点。它只用来帮助重新观察，不会直接触发点击。纹理不足、候选重复、人工输入和失焦都不提供建议。失败后需重新移动或用新图复核，不能直接重复旧的裸坐标点击。

[本地落点校验页](examples/landing-check.html) 含静态目标和悬停后移位的目标。可在独立离线浏览器中测试，具体见[验收记录](docs/landing-recheck.md)。

## 文件保存和拖放

- 确定文档窗口支持 Ctrl+Shift+S 时，用 `save_as(title=文档完整标题或编号,path=完整路径)` 切换并打开系统另存为。已有系统对话框用 `save_as(path=完整路径)` 读取文件名框、填写、回读、确认一次，等待文件落盘。标准文件类型列表能明确匹配扩展名时，会先选择对应格式。使用已存在的本地目录，不覆盖已有文件。输入完成后最多等 1.6 秒仅读回文件名，提交之前再次确认格式、名称和文件不存在。发现已有对话框时复用同一文档所属的弹窗。发生覆盖提示时不要确认，先核对实际名称。空文件、占用中的文件、扩展名不符或常见图片无法解码，均不报告保存成功。图片验证上限为 64 MiB、累计 4000 万像素和 128 帧。
- 将已保存的本地文件从资源管理器拖入另一个现有窗口，用 `drag_file(path=完整路径, title=目标窗口标题或编号)`。先核实源文件、窗口和目录，再调用系统外壳展示选中的文件。临时并排两个窗口，检查选中项、落点和可见性后执行一次真实鼠标拖放，再尝试恢复窗口位置。
- 对话附件须传 `expect_label` 精确匹配会话标题。明确授权选择左侧栏条目时，可用 `select_if_needed=true` 在标题未命中时找唯一精确名称并二次定位，选中后再核对标题。支持用 `side_region` 限定并排前的侧栏，`header_region` 限定标题区域，`drop_at` 指定并排后的落点，均用窗口千分比。松手前复核窗口身份和标题位置。只显示文件名的目标可用拖放前后的局部像素差异和 OCR 核对新增文件名。默认有标题时落在靠下编辑区，否则为窗口中央。若目标接受方式不明确，先观察。工具本身不按发送键。松开后只复核，不能自动重拖。`check_only=true` 只检查本地图片预览，不触发输入。
- 需要单独选中文件时用 `windows(mode="reveal",path=完整路径)`。手动并排用 `windows(mode="arrange",title=来源窗口,other=目标窗口)`，用 `windows(mode="restore")` 恢复该布局。并排后须刷新坐标。
- `browse(mode="blank")` 打开单独的离线空白页供拖入本地图片。关闭用 `browse(mode="close")`。`browse(mode="local",path=完整路径)` 可预览本地 UTF-8 静态 HTML，大小上限 2 MB，隔离浏览器禁用网络、脚本和表单提交。省略 `url` 和 `path` 可以重读该离线页面当前呈现的文本或表格。折叠内容需先展开，重读不会访问公网或向 Excel 来源列表中添加本地路径。附件区可接收本地选择，关闭窗口即消失。可用 [离线附件页](examples/offline-form.html) 复测相似名称选择与拖拽，用 [文本校对页](examples/pointer-page.html) 复测鼠标选词和滚动。
- `observe` 的文字发现支持空白、全半角及标点规范化，优先返回精确匹配。没有直接命中时只给出相近文字作为线索，重新观察后再决定。

## 跨软件任务

Windows 版可让模型从应用关闭状态完成网页查证和建表。需要已安装的 Microsoft Edge 或 Chrome，以及可正常打开的 Microsoft Excel 桌面版。依赖安装不会启动这两个应用。

- `browse(url="https://devguide.python.org/versions/", mode="table")` 打开独立可见的浏览器，读取整行数据。用 `query` 筛选多个片段，以竖线分隔。后续省略网址可查询当前页。正文用 `text`，链接用 `links`，仅开页面供图像交互用 `view`。浏览器通过 Playwright 驱动，不复用日常浏览器的登录信息。
- `excel(filename="时间差", headers=["结束","开始"], rows=[["2025-03-03","2025-03-01"]], difference=["结束","开始","相隔天数"])` 用真实 Microsoft Excel 建表并计算日期差。支持 1 到 200 行、1 到 16 列，拒绝原始公式和覆盖已有文件。保存后重开核对，文件位于 `.computer-use/exports`，附本轮访问过的来源链接。成功后自动关闭本轮专用窗口。中途取消时用 `browse(mode="close")` 清除本轮网址记录和专用浏览器。同一连接中请按顺序完成一批任务。
- `switch_app(title="窗口标题", query="目标词")` 按完整标题选中已有窗口，校验可见性并绑定窗口与进程。可选 query 仅返回精确匹配的中心点。空标题解除绑定。`launch` 仅适用于计算器、记事本、字符映射表等列出的系统工具。微信只允许复用已有会话，不能再次启动。操作前可通过 `window`、`expect_label`、`expect_region` 复核窗口和标题区。失焦、收件人有歧义、已有草稿或发送结果不明时停止，避免误发和重复发送。

- `submit_once(ticket=…)` 只适用于由操作者在本机事先逐条授权、已写入且核验过的单行草稿。它不生成或补写消息。授权在本机绑定已有窗口、进程、收件人、草稿、可见发出记录与有效期。工具领取授权后才会按一次 Enter，之后无论结果如何均不会自动重试。没有授权文件时该工具不可执行。OCR 检查和本地审计只能证明客户端状态，不能证明收件人已读。该机制不等同于宿主级别的权限隔离。

跨软件日志记录在 `.computer-use/cross-app.jsonl`，包含工具用时、网站域名及 Excel 进程号等元数据，不记录页面正文或工作簿内容。

## 使用通用桌面 Skill

[computer-use 的 SKILL.md](src/skills/computer-use/SKILL.md) 在 MCP 初始化时作为 `instructions` 下发。工具定义和操作规则都不依赖特定模型。支持本地 Skill 文件的其他宿主也可直接加载 `src/skills/computer-use`，同时连接 `computer` MCP。Skill 文件本身不会安装桌面后端。

模型根据用户目标、当前界面和可用工具选择路线。专用工具提供常见操作的捷径。遇到自绘按钮、自定义导出面板、只读字段或没有直接对应工具的任务时，可以组合观察、菜单、快捷键、视觉判断和鼠标操作。工具不会因为文字相近就自动改点另一个目标。

只知道目标名称时可以直接调用 `act`。本机先在前台查找唯一可用的精确匹配，有歧义就返回候选，不会随意点击。分组或位置很重要时，先用 `observe` 缩小范围，选出短编号。下面的编号只用于举例。

| 工具 | 参数 | 在本机完成的工作 |
| --- | --- | --- |
| `act` | `{"kind":"click","target":"保存","check":"已保存"}` | 定位，执行一次，查找目标状态并返回证据 |
| `act` | `{"kind":"set_value","target":"标题","text":"周报"}` | 替换可编辑字段，尝试在本机精确读回 |
| `act` | `{"kind":"type","text":"第一行\nSecond line"}` | 向已聚焦的文档插入整段文字，保留空格、换行和大小写 |
| `act` | `{"kind":"click","buttons":["8","6","加","5","7","等于"],"window":"计算器"}` | 同一固定面板内按顺序调用原生按钮，返回完成数 |
| `gesture` | `{"action":"key","window":"w3","sequence":["2","2","+","7","enter"]}` | 在固定面板依次按下和释放各键，检查窗口并返回已完成步数 |
| `observe` | `{"mode":"tree","query":"编号|金额","limit":8}` | 一次查找多个候选，只有观察支持这种分词，操作目标仍然按字面精确匹配 |
| `observe` | `{"query":"预览","limit":5}` | 筛选候选，同名控件尽量附带父级名称 |
| `act` | `{"kind":"click","target":"e12"}` | 复用这一轮观察里的控件，优先通过原生接口操作 |
| `act` | `{"kind":"move","target":"v7"}` | 移到对应的文字或图标，局部复核，只悬停 |
| `act` | `{"kind":"click","target":"v7","verify":true}` | 复核后点击，附带像素变化范围 |
| `observe` | `{"mode":"tree","limit":80}` | 获取精简控件树，不截屏。需要完整边界时添加 `positions=true` |
| `observe` | `{"mode":"both","limit":12,"region":[100,200,680,320]}` | 在同一窗口采集控件、可见文字和位置，适合关联表格里的标签和同名按钮 |
| `observe` | `{"mode":"pixels","region":[100,200,300,80]}` | 首次记录基准，再次返回像素差异与变化范围，不做 OCR |
| `observe` | `{"mode":"icon","query":"search"}` | 查找 `.computer-use/templates/search.png`，歧义时拒绝猜测 |
| `observe` | `{"mode":"ocr","query":"保存","region":[100,200,300,80]}` | 只读指定区域，返回文字编号和屏幕中心点 |

`observe` 的 `region` 用屏幕坐标 `[x,y,宽,高]`，允许负坐标，视觉区域会裁到前台窗口内。默认最多返回 40 项，`limit` 可选 1 到 200。`both` 按来源分别限量，默认每种最多 12 项，控件和文字可能指向同一对象。只看原生控件时用 `tree`，不必再查 OCR。编号 `e…` 对应控件，`v…` 对应文字或图标。每次观察都会产生新编号，只使用当前结果。旧客户端的 `action_json` 参数仍可用，新调用直接传字段。其余动作包括 `type`、`key`、`scroll` 和 `wait`，滚动量为正表示向下。

通过新接口点击或填写后，本机会比较同一前台窗口的两次控件树，默认只带回最多 4 个新增或状态改变的控件，省略输入框内容。指定 `check` 会改为查找该结果文字，最多返回 3 个候选。看不到预期结果时先观察，避免重复提交。

### 证据不足时怎么继续

- `NOT EXECUTED` 表示目标动作尚未发出。可先判断哪条信息缺失，再选择其他入口、观察区域或已有编号。重名时比较位置和分组。例如两行都有「预览」，行名画在画布上，可以用 `both` 同时看行名中心和按钮边界，再选择相应的控件编号。若要看附近其他文字，不要用只包含按钮名的过滤条件。
- 连续观察得到相同的标签、位置和状态时会提示重复，仍允许模型继续观察。只读窗口查询和未命中的名称查找会保留已有图号。使用图号时仍会检查有效期、窗口身份和几何位置。控件编号则以最近一次控件观察为准。
- `UNVERIFIED` 表示操作效果不明确。例如按钮已按下但应用回执丢失，先只读核对结果。遇到 `PARTIAL` 还要核对哪些动作已经完成。授权要求、人工接管和停止信号始终有效。

### 批量操作与输入核对

- `window` 可指定前台窗口标题片段或当前编号。需要切换时模型可用 `switch_app`。一次启动恢复多个窗口时返回该程序的候选，保留其他程序已有编号。若同一可见窗口改名，工具可提供新编号。旧编号不再可用，先核对当前文档。独立模态窗口仍需明确选中。
- `gesture(action="key")` 的 `keys` 表示一个组合键，`repeat` 用于重复。顺序按键可指定 `window` 和 `sequence`，每步是单键或带修饰键的组合键，长度为 1 至 24 步。所有键先预检，执行中检查前台、按键释放和中断。序列中的单个大写英文字母会带 Shift，可按键盘布局推导部分标点需要的 Shift。需要精确文本时优先用可读回的输入方式。单独使用 Tab 或 Shift+Tab 后，若系统提供了控件身份，反馈会指出焦点是否变化。
- `buttons` 接收同一固定面板的 2 至 12 个低风险按钮名称。每组先检查名称和可用性，再逐个调用同一批原生控件，期间检查前台和停止信号。不能和 `force`、`target` 混用。跨页面、敏感操作及依赖上一步结果的动作应分开做。若返回 `PARTIAL`，先核对界面，只处理尚未完成的部分。
- Windows 版 `type` 使用 UTF-16 输入事件，不改剪贴板。指定 `target` 时要求文本区域已有焦点。支持的短文本字段会返回 `verified by field readback`，表示读回后核对了内容与空格，换行按统一格式比较。密码框、过长文本或不支持读回时仍需另行检查。遇到部分输入或读回未确认时不要直接重发。
- 实测覆盖 Windows 计算器、字符映射表和记事本。每轮先用新会话，通过 Claude 的本地连接器操作，并在应用内独立核对结果。为了便于复现，可让计算器从零开始计算 37×24、在字符映射表中填写 XΩ9、在独立空白记事本窗口写入两行带空格的中英文。避免用正在编辑的工作资料做测试。

### 陌生界面与绘图验收

- 独立离线浏览器中的[物料台](examples/dispatch-board.html)、[复核台](examples/review-desk.html)和[线路校样](examples/route-proof.html)提供折叠区、禁用按钮、易混记录和图形任务。可参考[实机记录与验收方法](docs/adaptive-desktop.md)。
- 窗口图中清晰、孤立的线条可得到本地估算的顶点与宽高比，坐标来自返回图像。线条过小、截断、交叉或与背景混在一起时可能没有提示。提示只提供观察证据，不执行绘制。
- 多段拖动会比较拖动前后的局部像素，在折点和各段内部取样。只有终点变化时应检查工具、画布和笔迹。拖动滑块、框选或移动对象时，最终界面可能本来就不留轨迹，需按各自的目标验收。

### 怎样避免点错

- 采用控件树时，Windows 复用原始 UIA 句柄。执行坐标点击时，可通过实时控件边界、落点命中的控件或其父控件验证目标。
- 使用 `v…` 编号时，本机负责换算屏幕位置并在悬停后重新识别。旧接口直接提供裸坐标且没有匹配的观察结果时，仅检查指针位置，返回 `position only`。
- 目标移动时更新坐标，最多尝试 3 个落点。前台变化、指针被移开、目标丢失、文字歧义或落点反复跳动都会停止。只重试定位，最终最多点击一次。失败后重新观察。
- `verify=true` 比较动作前后的可见画面。光标闪烁和动画也会改变像素，判断是否保存或提交成功仍需检查界面状态。

### 本机计算和数据边界

`auto` 模式优先读取前台控件树。缺少目标时优先匹配已配置的图标模板。需要读取文字时，Windows 优先复用系统 OCR。缺语言包、引擎不可用、没有文字或指定关键词未命中时，自动尝试已安装的 RapidOCR。两种引擎各缓存最近一次识别，窗口移动后按新的原点换算坐标。模板适合固定缩放的图标，缩放或主题变化后可能需要重新采样。

`observe` 和后台定位只返回文字、坐标和状态。`vision` 会把图片直接交给当前模型，Claude 客户端可能保留截图或写入对话记录。MCP 默认不落盘截图。将 `agent.vision` 设为 `false` 可以关闭模型取图，单独禁用显示器取图可设 `agent.display_capture=false`。返回的文字可能含有敏感内容，仍会进入调用方的模型上下文。使用 `region`、`query`、`limit` 缩小范围。操作日志在 `.computer-use/audit.jsonl`，省略输入正文，但可能含有目标名称和错误信息。

动作期间按 **Esc** 停止。收到停止指令后，只有用户明确要求恢复时才使用 `observe(resume=true)`。创建 `.computer-use/STOP` 可以持续阻止操作，文件存在时 `force` 也不会执行。安全策略对已知危险名称和组合键做启发式拦截，无法识别所有危险操作。只有在用户明确同意该次操作后才可使用 `force=true`。

## 预览与测试

```powershell
.\.venv\Scripts\python.exe -m examples.overlay_demo
.\.venv\Scripts\python.exe -m examples.benchmark
.\.venv\Scripts\python.exe -m examples.overlay_demo --video preview.mp4
uv sync --locked --extra dev --inexact
.\.venv\Scripts\python.exe -m pytest -q
```

只读演示不会移动鼠标或点击。生成视频需要 ffmpeg。基准脚本只使用合成界面，输出冷启动、画面变化、缓存和局部识别耗时，以及返回文本的字符数。字符数与不同模型的 token 数没有固定换算关系。

## 可选的自主任务模式

复制 `config.example.json` 为 `config.json`，填写提供 OpenAI 兼容 Chat Completions 接口的模型和地址。也可以通过 `COMPUTER_USE_CONFIG` 指定路径，通过 `COMPUTER_USE_API_KEY` 提供密钥。可分别配置 `agent.ocr_engine`（`auto`、`windows`、`rapidocr`）、`agent.use_visual_fallback`、`indicator.overlay` 和 `indicator.hotkey`。

```powershell
.\.venv\Scripts\python.exe -m examples.run_task "查看当前窗口标题"
.\.venv\Scripts\python.exe -m src.mcp_server
```

直接启动 `src.mcp_server` 额外提供 `run_task`，会调用独立配置的模型。独立循环可用 `{"kind":"observe","mode":"both"}` 请求下一次观察。目标缺失或定位失败且确定未触发目标动作时，把失败原因和新界面交回模型。相同画面下重复相同的无效决定、结果不明、接管和权限拦截会结束本次自动执行。自动安装的 Claude 入口固定使用直接模式。Mac 实机测试使用直接模式，测试范围见上方的 Mac 安装说明。

## 用同一份 Skill 测试不同模型

`examples.model_smoke` 只发送内置合成样本。使用可访问的 OpenAI 兼容服务，设置 `MODEL_BASE_URL`（以 `/v1` 结尾）、`MODEL_ID`，需要认证时再设置 `COMPUTER_USE_API_KEY`。

```powershell
.\.venv\Scripts\python.exe -m examples.model_smoke --base-url $env:MODEL_BASE_URL --model $env:MODEL_ID --mode tools
```

- `brain` 检查 JSON 动作和模拟表单，包含控件 ID 更新、同名按钮、负坐标、目标移动、歧义等待和任务终止。自动执行路径会拒绝没有目标依据的坐标点击。
- `tools` 将实际的 Skill 说明和基础工具 `observe`、`act` 的定义发给模型。模型可以连续调用工具，真实处理函数对接内存中的模拟窗口。包含陌生菜单、行名与按钮分属不同信息源、顺序反转、回执丢失及重命名等场景。验证以用户要求、可见结果和实际副作用为准，允许不同的可逆探索路径。验收核对实际动作、状态变化和必要的结果证据，覆盖同名控件、表单、OCR、跨屏定位、悬停移动和安全停止。测试不会触控真实桌面。识别结果由测试数据提供，实际 OCR 另用 `examples.benchmark` 测试。
- `both` 依次运行两项。用 `--repeat 3` 做重复回归，`--max-tokens` 可调整每次工具调用的模型输出上限（默认 1024）。回复截断会单独报错，禁止执行残缺动作。任一断言失败时脚本以非零状态退出。

测试模型不必支持图像输入。结果只代表这些合成样本，无法覆盖 Claude 客户端路由、长上下文和真实软件的全部交互。真实接入应另外核对客户端连接器和本地动作审计。
