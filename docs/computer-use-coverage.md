# 桌面操作能力对照

以 [Claude Computer Use API 的动作定义](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool) 为基准。下表是 Windows 版 `computer` 的功能映射。使用 Claude App 第三方模型时走 MCP，不能直接把官方请求体原样发给这个工具。

| 官方动作 | MCP 用法 | 验证范围 |
| --- | --- | --- |
| screenshot | `vision()` 取前台窗口，`vision(focus="准确标题")` 切换并取图，`vision(display=true)` 取所在显示器 | 真实窗口 PNG 通过 Claude 到达视觉模型。整屏映射另做自动化测试 |
| zoom | `vision(frame="…",region=[x,y,w,h])` | 画布盲读、网页缩放、滑块实测 |
| left_click | `act(kind="click",target="…")` 或 `gesture(action="click",…)` | 控件和图像坐标实测 |
| right_click | `gesture(action="right_click",…)` | 真实浏览器菜单经界面树确认，增加菜单归属检查后原位等待并收起通过 |
| middle_click | `gesture(action="middle_click",…)` | 一次用中键启动滚动、移开指针并到达第二页。未移动指针的复测没翻页 |
| double_click | `gesture(action="double_click",…)` | 实机双击选中单词，另测中断 |
| triple_click | `gesture(action="triple_click",…)` | 实机三击选中整段，另测中断 |
| left_click_drag | `gesture(action="drag",frame="…",points=[[x1,y1],[x2,y2],…])` | 真实画图折线、Edge 页面拖放、水平滑块。可指定 drop_window。`drag_file` 已实测从资源管理器拖到离线浏览器和已有会话输入区 |
| mouse_move | `gesture(action="move",…)`，或按控件名 `act(kind="move")` | 移离遮挡、拖动中移动均实测 |
| left_mouse_down | `gesture(action="down",…)` | 实际保持左键跨工具回合。30 秒超时释放 |
| left_mouse_up | `gesture(action="up")` | 真实网页反向换位后松开 |
| cursor_position | `observe(mode="cursor")` | 实测指针与三击落点一致。负坐标另做离线测试 |
| scroll | `gesture(action="scroll",direction="left",amount=3)` | 实测垂直滚动到校对页。横向滚轮和修饰键另做事件测试 |
| type | `act(kind="type",text="…")` | Windows Unicode、中英文和换行实测 |
| key | `gesture(action="key",keys=["left"],repeat=2)` | 支持 1 至 100 次，网页滑块实测 |
| hold_key | `gesture(action="hold_key",keys=["home"],duration=0.45)` | 持续时间上限 300 秒，真实滑块回零 |
| wait | `act(kind="wait",seconds=1)` | 0 至 300 秒，短等待实测，停止信号中断 |

## 输入与视觉

- 调用 `vision` 后，模型使用刚返回的图像像素。区域按左上角和宽高表示。局部放大会产生新的图号，新图取代旧图，120 秒后过期。不带图号的输入点使用系统物理坐标。显示器布局、缩放、窗口身份或位置变化时重新取图。
- 修饰键通过 `modifiers` 传入。拖放支持多段轨迹，动作前检查落点，移动时检测外部指针变化。完成后会汇报轨迹周围的像素变化，业务结果仍须复核。分段拖动优先在一次工具调用内完成，单独按下时只允许继续移动和松开。
- 需要精细定位时在完整轨道周围保留少量空白并局部放大。局部识别到唯一轨道才会提供 `track_fraction`。输入前重新核对手柄与轨道。图中有多个滑块、被遮挡或无法识别时，使用新图上的明确坐标。
- 普通观察、像素比较和 OCR 只返回文本。`vision` 会将选中画面发给当前模型，客户端可能保存图片或写入对话记录。支持在配置中关闭图片和整屏抓取。

## 应用与会话

对照 [Claude Desktop 说明](https://support.claude.com/en/articles/14128542-let-claude-use-your-computer-in-cowork)，宿主权限管理和操作系统能力取决于平台。这里提供的是本地实现。

- `windows` 列出窗口并分配短编号。同名时用最新编号，窗口关闭、标题变化或句柄被复用时需重新确认。`locate` 在后台按窗口句柄采集并本地识别，只返回指定标签的精确匹配点。`read`、`invoke`、`set_value` 仅在原生 UIA 控件支持时可用。应用自身可能主动弹出窗口。后台不发送实体按键或鼠标事件，不保证最小化或受保护内容可读。
- `switch_app` 切换并绑定已有窗口。只允许显式启动指定系统工具。消息软件不使用启动路径，避免开出新登录实例。焦点不符时应重新定位，不盲目重放。桌面输入期间按 Esc 可中断，人工按键、鼠标按钮或滚轮可中断手势。
- 可选应用规则支持禁止、只读、带标题校验的文件拖放、控制、按进程请求临时许可。配置规则后显示器级取图不可用。默认没有开启逐应用询问。规则作用于本地桌面感知和输入，专用网页与 Excel 接口另有范围限制。没有系统级隔离桌面，权限模型与官方宿主不同。
- `browse` 使用专用可见浏览器，`view` 只打开页面供视觉交互。后台数据提取支持公开 HTTPS 页面，未接管私人浏览器配置或登录凭据。`excel` 通过桌面 Excel 原生接口创建新表，保存并重开验证，不修改已有工作簿。
