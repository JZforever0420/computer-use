# Computer Use 功能覆盖审查

2026-12-30 · Windows 直接模式 · 代码、离线回归与实机验收

**官方 17 个基础动作都能找到对应入口。** 每项都有至少一个相关场景的实机记录。右键菜单的打开与收起分开验收。整屏截图、权限策略、坐标协议和无人值守能力应单独评估。

## 一、如何读这份审查

- **实机** 指 [项目已有验收记录](computer-use-coverage.md) 或 [使用说明中的实测](../README.md) 明确提到的场景。下表只认定对应的场景，不外推到同名动作的全部参数、应用或操作系统。
- **离线** 指仓库内有相应的假设备、图像夹具或内存 MCP 测试。这能检查事件顺序、参数和保护逻辑，无法证明应用真的接收了动作。
- **实现** 指能从已注册的 MCP 入口追踪到执行路径，但没有查到该入口的专项实机或离线断言。

初查有 11 项已留实机记录，5 项只有离线测试，1 项只确认了入口。随后由 Claude App 第三方模型在独立 Edge 中补测这 6 项，检查选区、菜单、鼠标位置和跨页内容。下表合并历史验收及本次复测，不代表所有动作组合都能成功。

## 二、官方动作到本地工具的映射

[Anthropic Computer use tool 参考文档](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool) 列出 17 个动作。表中简写的动作名均为 MCP 参数，例如 `gesture("drag")` 代表 `gesture(action="drag", points=…)`。

| 官方动作 | Windows MCP 调用 | 最高证据及限制 |
| --- | --- | --- |
| `screenshot` | `vision()`，整屏用 `vision(display=true)` | 实机有前台窗口 PNG 到模型的记录。当前显示器整屏仅有离线验证，配置应用规则会禁止整屏 |
| `zoom` | `vision(frame=图号,region=[x,y,w,h])` | 实机有画布、网页和滑块局部观察。返回新图号 |
| `left_click` | `gesture("click")`，控件也可用 `act(kind="click")` | 实机有控件和坐标点击。原生控件调用不一定移动鼠标 |
| `right_click` | `gesture("right_click")` | 实测右键弹出原生菜单，经独立界面树确认。首次被误判为失焦。修复后同一弹出菜单停留 5 秒，经核实自动收起，未选命令 |
| `middle_click` | `gesture("middle_click")` | 在独立 Edge 用中键启动自动滚动并移动指针，无滚轮或按键事件，读到第二页校对码。后续复测中模型未移开指针时未翻页。中键按住移动单独做离线测试 |
| `double_click` | `gesture("double_click")` | 实测双击选中 harbor 单词，选区高亮可见 |
| `triple_click` | `gesture("triple_click")` | 实测三击选中整句英文，选区明显宽于双击 |
| `left_click_drag` | `gesture("drag")`，支持路径点和跨窗口目标 | 实机有画图折线、网页拖放和滑块操作。文件拖放另有专用入口 |
| `mouse_move` | `gesture("move")` 或 `act(kind="move")` | 实机有移开遮挡和拖动中移动 |
| `left_mouse_down` | `gesture("down")` | 实机有跨工具回合保持左键，约 30 秒后自动释放 |
| `left_mouse_up` | `gesture("up")` | 实机有分段拖放后释放。只释放本会话持有的按键 |
| `cursor_position` | `observe(mode="cursor")` | 实测指针读回 (881,624) 与三击落点相同。负坐标另做离线测试 |
| `scroll` | `gesture("scroll",direction=方向,amount=格数)` | 实测向下滚动到第二页并读出 MX-842。水平滚轮及修饰键组合另做离线测试 |
| `type` | `act(kind="type",text=文字)` | 实机有记事本中英文、换行、空格及短字段读回。密码字段和无法读回的编辑器除外 |
| `key` | `gesture("key",keys=键名列表,repeat=次数)` | 实机有网页滑块按键。可传 1 至 100 次，未实测所有组合 |
| `hold_key` | `gesture("hold_key",keys=键名列表,duration=秒数)` | 实机有短时保持按键，最长 300 秒的边界仅能从实现确认 |
| `wait` | `act(kind="wait",seconds=秒数)` | 实机有短等待。实现接受 0 至 300 秒并检查中断 |

**实现依据**　[工具注册](../src/mcp_server.py)、[视觉与手势桥接](../src/interaction.py)、[图像几何](../src/vision_frames.py)、[实体输入](../src/gestures.py)、[指针读取](../src/edge.py)、[动作模型](../src/models.py)。

**离线依据**　[手势事件与中断](../tests/test_gestures.py)、[内存 MCP 收发](../tests/test_interaction.py)、[负坐标、缩放和图号失效](../tests/test_vision_frames.py)、[落点与移动目标](../tests/test_targeting.py)、[输入回读](../tests/test_live_fixes.py)。[安装器自检](../scripts/setup_claude.py) 核对工具列表、握手、一次观察和短等待，不能代替整套实机测试。

### 跨调用检查的验证边界

[落点复核](../src/pointer_guard.py) 和 [真实输入监听](../src/hotkey.py) 在上述桌面试验后新增。移动后等待、同一窗口里焦点切换、鼠标被移走再移回、遮挡、控件替换和正常原位按下均有离线或内存 MCP 测试。后续在真实 Claude App 中补测了跨推理的鼠标位移、键盘焦点切换、整个前台切换及目标移动。见[落点复测](landing-recheck.md)。人工指针移出后原路返回及跨屏负坐标仍只有离线证据。

## 三、接入官方 API 还差什么

官方参考中的当前接口为 `computer_toolset_20260801`，旧式单工具 `computer_20251124` 的参数不能照搬。项目在 [Windows 安装入口](../scripts/claude_mcp.py) 通过名为 `computer` 的 stdio MCP 注册 **12 个工具**。一个工具可承载多个动作，两种数量不能直接相减。

| 契约 | 官方 API | 本项目及差距 |
| --- | --- | --- |
| 动作分发 | 成员名与 `toolset_name` 共同标识动作，无统一的 `action` 字段 | MCP 用 `vision`、`gesture`、`act`、`observe` 等工具及各自字段，缺少官方协议转换层 |
| 批处理 | 同一响应可携带多个动作，客户端按顺序执行并逐一返回匹配的结果 | 固定按钮序列和路径点可本地执行，未提供官方混合动作批次及逐项回执协议 |
| 坐标 | 点、指针位置和缩放范围都以完整截图像素为基准。放大后仍沿用原图坐标，区域用两角点 | 有图号时用最新图像内的坐标，放大后改用新图。无图号时用桌面物理像素。区域为起点加宽高。后台窗口和拖附件的部分区域参数另用千分比 |
| 配置与返回 | 支持逐成员启用和延迟加载。截图或缩放需返回符合模型限制的图片，失败按工具结果标错 | 图片和整屏可分别关闭。默认长边 1280，代码允许最高 4096，未按各模型图像预算自动调整。部分业务失败为文字状态，不能只检查 MCP 传输是否成功 |

以上差异可对照 [官方工具参数、批量动作与缩放约定](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool)。例如模型在放大图上给出一个点，如果宿主按原始整屏解释，桌面上可能落到完全不同的位置。

## 四、与 Claude Desktop 产品范围的差异

[Claude 帮助中心的桌面产品说明](https://support.claude.com/en/articles/14128542-let-claude-use-your-computer-in-cowork) 另行规定工具路由、应用授权和前后台行为。Windows 本地 MCP 覆盖的范围如下。

| 维度 | 现有实现 | 差距与实机范围 |
| --- | --- | --- |
| 应用发现与切换 | `windows` 查询已有窗口、编号、并排和恢复。`switch_app` 可复用现有会话，启动范围有限 | 官方可在用户开启后发现已安装应用。项目缺通用安装目录检索。遮挡、托盘和多实例仍需复核 |
| 后台操作 | 通过窗口画面精确定位，原生控件支持时可在后台读取、调用或填值 | 官方在 macOS 15 及以上有后台模式。项目未实现等价的后台键鼠或锁屏流程。增强工具主要在 Windows 注册 |
| 应用权限 | 支持按进程设置禁止、只读、询问、控制和有限拖放，含空闲及会话到期配置 | 默认未启用逐应用询问。未实现与官方相同的应用分类限制、审批界面或提示注入分类器。第三方模型不能假定内置保护自动生效 |
| 跨应用任务 | `browse` 读取独立浏览器，`excel` 创建并重开工作簿，`slides` 将已核实的表格转为可编辑演示文稿，`save_as` 操作原生保存对话框，`drag_file` 从文件管理器拖放，`submit_once` 复核既有草稿 | 项目有浏览器到 Excel 和文件拖放的实机记录。专用接口不能证明全程只靠鼠标键盘成功。附件预览不能证明已发送，草稿核验不能证明已读 |
| 停止与恢复 | Esc、停止文件、人工输入接管、手势超时释放和窗口变化拦截 | 依赖本机权限、可见状态和宿主会话，未实现系统级隔离。前台竞争或窗口失焦时不能保证无人值守完成 |

代码依据见 [跨应用工具](../src/cross_app.py)、[应用授权](../src/window_access.py)、[配置默认值](../src/config.py)、[后台控件](../src/background.py)、[文件拖放](../src/file_drop.py)。[Claude Code CLI 的 Computer Use](https://code.claude.com/docs/en/computer-use) 有独立的平台和启用条件，不应把 CLI 的产品能力计入该 MCP。

## 五、下一批最有价值的验收

1. 扩大真实窗口测试，覆盖非浏览器菜单、水平滚轮及双击打开文件。分别检查操作系统和应用响应。
2. 同时验证整屏取图和指针读回。在负坐标副屏及两种 DPI 下从截图选点、局部放大、移到目标并检查坐标。窗口移动、遮挡和旧图号必须中止。
3. 用两种应用分别复测拖放与恢复。记录源文件是否保留、目标是否仅出现一次预览、窗口是否回到原位置、人工接管后按键是否全部释放。将执行失败、主动中止、结果未核实和成功分开统计。
