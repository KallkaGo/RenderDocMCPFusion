# RenderDoc MCP Fusion

RenderDoc MCP Fusion 为 MCP 客户端提供 RDC 抓帧分析工具。多个客户端可以共用一个本地后台服务。

0.1.0 提供 50 个 MCP 工具。它可以查询绘制、着色器、资源和像素，读取 GPU 性能计数器，并导出绘制包及 Unity 导入包。可用能力取决于回放后端、抓帧内容和本机环境。

## 运行要求

| 项目 | 要求或版本 |
| --- | --- |
| Fusion | 0.1.0 |
| 操作系统 | Windows x64 |
| Python | 3.11 或更高版本 |
| GUI 模式 | 本机安装 RenderDoc；已适配 1.46 |
| headless 模式 | 附带引擎 v0.3.0，本机构建，使用 RenderDoc 1.46 |
| 回放硬件 | 与抓帧兼容的 GPU 和驱动 |

本文使用以下术语：

- **客户端**：发起 MCP 请求的应用，例如 Codex 或 DeepSeek Harness。
- **连接器**：由客户端启动的 stdio 进程。它向共享服务转发请求。
- **共享服务（Hub）**：执行 MCP 请求和管理回放资源的后台进程。
- **GUI 模式**：使用 RenderDoc 窗口回放抓帧。
- **headless 模式**：使用无窗口引擎回放抓帧。
- **捕获句柄**：`open_capture` 返回的 `capture_id`。后续请求用它指定抓帧。

## 安装

1. 安装 Python。
2. 在完整项目目录中执行：

   ```powershell
   python -m pip install .
   ```

3. 如需使用 GUI 模式，安装 RenderDoc。

安装包包含连接器、GUI 桥接和 headless 运行文件。普通安装不需要手动创建 `.venv`，也不需要设置 `RENDERDOC_FUSION_ROOT` 或 `PYTHONPATH`。安装后可以从任意目录启动，原源码目录可以移走。

## 配置客户端

客户端必须支持本地 stdio MCP。安装程序不会自动修改客户端配置。

在安装时使用的 Python 环境中，生成服务配置：

```powershell
python -m renderdoc_mcp_fusion --print-config
```

如果 Python 的 Scripts 目录已加入 `PATH`，也可以执行：

```powershell
rdc-mcp-fusion --print-config
```

追加 `--output mcp-config.local.json` 可保存配置。命令只创建新文件，不覆盖已有文件。

生成的配置使用当前安装的绝对路径。下面的路径仅作示例。请使用命令实际生成的路径。

```json
{
  "mcpServers": {
    "rdc-fusion": {
      "command": "C:\\Python313\\Scripts\\rdc-mcp-fusion.exe",
      "args": []
    }
  }
}
```

如需通过 CC Switch 管理配置：

1. 在 MCP 面板新增自定义服务。
2. 将服务器 ID 设为 `rdc-fusion`。
3. 将传输类型设为 `stdio`。
4. 将 `mcpServers.rdc-fusion` 内的对象填入单个服务配置。该对象包含 `command` 和 `args`。如需指定 RenderDoc 路径等选项，添加 `env`。
5. 保存配置，并启用目标客户端的同步开关。
6. 在目标客户端重新连接 MCP，或重启客户端。

外层 `mcpServers` 用于完整配置文件。不要将外层对象填入单个服务配置。客户端使用 stdio 连接；不要在配置中填写共享服务内部的 HTTP 地址。

CC Switch 负责转换客户端配置格式。可用的同步目标取决于所安装的 CC Switch 版本。具体操作见 [CC Switch MCP 管理文档](https://github.com/farion1231/cc-switch/blob/main/docs/user-manual/zh/3-extensions/3.1-mcp.md)。

在源码目录运行 `python scripts/check_install.py`，可检查两个独立 MCP 客户端是否共用一个服务。此检查不打开 RDC，也不验证所有客户端应用。

## 启动与共享

连接器收到 MCP 初始化请求后，自动启动或连接本机的共享服务。多个连接器同时启动时，进程锁可防止重复创建服务。

每个连接都有自己的连接器。MCP 请求和 RDC 路由由同一个共享服务处理。连接器通过带随机令牌的 Streamable HTTP 访问服务。服务只监听 `127.0.0.1`。请勿将此端口暴露到网络。

Windows 通过同一用户、同一会话中的 Explorer 启动共享服务。此方式用于将服务与连接器的进程回收范围分开。启动需要可用的交互桌面。桌面不可用或用户身份不一致时，启动会报错。

服务不接收聊天历史。请求结果只返回给发起请求的连接。每个连接必须取得自己的捕获句柄。

不同 RDC 使用不同回放后端。同一 RDC 在相同模式下可以共用回放资源。共用资源上的操作按顺序执行。多个连接使用同一个 GUI 时，事件选择状态也会共享。连接之间的消息隔离不提供操作系统级沙箱。

## 打开与分析抓帧

如果不知道文件路径，先调用 `list_captures`。它只列出指定目录中的 RDC 文件，不打开回放：

```json
{"directory":"C:/Captures","offset":0,"limit":20}
```

确定文件后，按以下步骤打开和分析：

1. 调用 `open_capture`，并指定 RDC 的绝对路径：

   ```json
   {"capture_path":"C:/Captures/scene.rdc","backend":"auto"}
   ```

2. 保存返回的 `capture_id`。
3. 在后续请求中传入这个句柄。例如，调用 `list_draws`：

   ```json
   {"capture_id":"从 open_capture 返回值复制","limit":20}
   ```

4. 查询管线、着色器、绑定或导出数据时，按工具要求传入实际返回的 `event_id`。请求不依赖 GUI 当前选中的事件。

| `backend` | 行为 |
| --- | --- |
| `auto` | 有匹配的旧窗口、指定了窗口或可以自动启动 RenderDoc 时，使用 GUI；否则使用 headless |
| `gui` | 使用 GUI；默认自动启动 RenderDoc 并加载桥接 |
| `headless` | 使用附带的无窗口回放引擎 |

自动启动 GUI 需要启用 `RENDERDOC_FUSION_GUI_AUTOSTART`，且配置的 `qrenderdoc.exe` 路径必须存在。默认路径为 `%ProgramFiles%\RenderDoc\qrenderdoc.exe`。其他安装路径需用 `RENDERDOC_FUSION_RENDERDOC` 指定。

GUI 启动或查询失败时会返回错误，不会自动切换到 headless。指定 `window_id` 时，目标窗口必须已经加载桥接和目标 RDC。连接器不会替换其他窗口正在查看的文件。

共享服务重启后，`list_instances` 的 `recoverable_gui_windows` 列出可重新接入的自动启动窗口。再次打开同一个 RDC 时，若只有一个匹配窗口，Fusion 会复用它；若有多个匹配窗口，调用会返回 `GUI_SELECTION_REQUIRED`，请从列表中选一个 `window_id` 重新打开。每个连接仍须取得自己的新 `capture_id`。手动启动的外部窗口仍需显式指定 `window_id`。

每个连接都必须调用 `open_capture`。不要复制其他连接的句柄。出现以下情况后，请重新打开抓帧并取得新句柄：

- 客户端建立了新连接。
- 共享服务已重启。
- RDC 文件内容已变化。
- GUI 已切换抓帧，或对应窗口已关闭。
- 回放资源已被回收。
- 原生回放发生致命错误，工具返回 `SESSION_LOST`。

### 只读分析中断后重新接入

普通查询不会替换旧句柄，也不会自行打开新窗口。GUI 模式的 `open_capture` 在 `meta.gui_window` 返回窗口和进程标识。要安全恢复，传回这个对象作为 `recover_window`，指定同一 `capture_path` 和 `backend="gui"`，不要同时传 `window_id`。原进程仍在或无法确认退出时，只连接原窗口，不切换其中的抓帧；确认进程已退出才允许复用其他匹配窗口或按配置重新启动。

恢复后使用返回的新句柄。文件标识和 `replay_epoch` 一致才能继续原来的读取；回放已变时应重新取证。不要自动重发结果不确定的导出。

## 生命周期

### 共享服务

共享服务跟踪的是 **stdio 连接器进程**，而不是聊天窗口或 RenderDoc 窗口。连接器首次使用共享服务时，登记自己的身份、进程 ID 和启动标识。Windows 上服务核对启动标识，持有该进程的句柄。新连接器不再开定时心跳线程或发送续期请求。仍在运行的旧连接器可以接入；服务只在首次登记时识别其进程，后续心跳不会控制退出时间。重新连接 MCP 后，客户端才会加载新版连接器。

- 连接器正常关闭 stdio 时主动注销。异常终止时，服务在下一次检查进程句柄时移除登记。连接器空闲或暂时不响应都不代表进程退出。
- 还有连接器时，服务继续运行。最后一个连接器离开，或服务启动后一直没有连接器时，服务等待 60 秒；期间有连接器接入就取消退出。
- 60 秒到期后开始关闭服务。已有 HTTP 请求最多可再等待 30 秒，清理资源也需要时间。
- 关闭聊天是否结束连接器由客户端决定。手动停止服务后，下一次 MCP 请求才会重新启动服务。

调用 `get_backend_status` 可查看生命周期状态：

| 字段 | 含义 |
| --- | --- |
| `lifetime` | 当前为 `mcp_connectors` |
| `connector_count` | 活动连接器数量 |
| `connector_watch` | `process`，按连接器进程存活状态判断 |
| `lease_timeout_seconds` | 兼容字段，值为 `null`，无需定时续期 |
| `shutdown_grace_seconds` | 退出宽限期，默认 60 秒 |
| `shutdown_in_seconds` | 剩余宽限时间；有活动登记时为 `null` |

### 回放资源

headless 回放的空闲回收与共享服务的退出倒计时分别工作。

- 默认模式为 `headless_mode="persistent"`。连续 300 秒没有实际操作后，服务释放回放引擎及对应句柄。
- `headless_mode="on_demand"` 在每次实际调用后释放回放引擎。下一次查询会重新加载。捕获句柄仍受 300 秒空闲期限限制。
- 状态查询和目录查询不延长回放资源的空闲期限。
- 正在执行或排队的操作不受空闲回收影响。
- `release_capture` 只释放本连接的句柄。最后一个 headless 句柄释放后，服务可停止对应回放。
- 关闭 RenderDoc 窗口会使对应 GUI 句柄失效，不影响其他 RDC。
- GUI 桥接的心跳只用于发现窗口。列表里暂时看不到窗口，不会使已连接的抓帧句柄失效。
- 接入后，Fusion 使用已核对的窗口和进程句柄。正常查询直接发往原窗口；桥接无响应时按请求超时报错。若通信失败，请重新打开捕获并取得新句柄。对可能已执行的操作，先检查结果再决定是否重试。

关闭连接器或共享服务不会关闭已有的 RenderDoc 窗口。请在不再需要窗口时手动关闭它。

## 查看进程与更新程序

### 查看进程

共享服务在 Windows 任务管理器中使用以下名称：

| 页面 | 名称 |
| --- | --- |
| 进程 | `RDC MCP` |
| 详细信息 | `RDCMCP.exe` |

使用新配置启动时，连接器启动文件名为 `rdc-mcp-fusion.exe`，其子进程可能显示为 Python。旧的 `renderdoc-mcp-fusion` 命令保留兼容；要使用新名称，请重新生成并更新客户端配置。RenderDoc 窗口对应 `qrenderdoc.exe`。请用 `get_backend_status` 返回的 `service_pid` 核对共享服务，避免把连接器退出当成共享服务退出。

共享服务使用基础 Python 的 `pythonw.exe` 和运行库生成专用启动文件。缓存默认位于 `%LOCALAPPDATA%\RenderDocMCPFusion\shared-service\named-runtime`。此过程不修改原 Python 安装。

专用启动文件的描述为 `RDC MCP`。Python 版本和版权信息保留。基础运行库变化后，程序会生成新缓存。`RENDERDOC_FUSION_SERVICE_DIR` 可更改服务状态和缓存目录。安装依赖中的 `pywin32` 提供 Windows 桌面启动和文件描述更新支持。

### 更新程序

**修改源码不会更新已运行的连接器或共享服务。** 普通安装还需要重新安装软件包。请在安装时使用的 Python 环境中执行以下步骤：

1. 在各客户端断开此 MCP 服务。
2. 查看旧服务状态，再停止旧服务：

   ```powershell
   python -m renderdoc_mcp_fusion.shared_service status
   python -m renderdoc_mcp_fusion.shared_service stop
   ```

3. 在项目目录安装新版本：

   ```powershell
   python -m pip install .
   ```

4. 如需更新窗口内的 GUI 桥接，关闭该旧窗口；否则保留它，后续可重新接入。
5. 在各客户端重新连接 MCP，以启动新连接器和新服务。如果工具列表仍是旧版，刷新客户端的 MCP 工具列表或重启客户端。
6. 重新调用 `open_capture`，取得新句柄。GUI 模式下可复用仍存活的旧窗口；新启动的窗口加载新桥接。

旧窗口仍运行启动时加载的桥接代码。跨服务重启复用不要求关闭旧窗口；要让独立心跳等桥接更新生效，需要新建 RenderDoc 回放窗口。指定旧 `window_id` 不会更新其中的代码。

停止共享服务会影响所有连接到它的客户端。重启前的捕获句柄全部失效。新旧版本不能共用同一个运行中的服务；版本不一致时会报错。

开发时可以执行 `python -m pip install -e .`。可编辑安装需要保留源码目录。修改代码后，仍须重启连接器和共享服务。

## Fusion Bridge

GUI 模式需要 Fusion Bridge 读取 RenderDoc 数据。自动启动流程通过 `qrenderdoc --python` 加载桥接，无需在扩展菜单中手动开启它。

请保留安装包自带的 `bridge_extension`。普通安装将它放在 Python 包的 `_resources` 目录中。可编辑安装直接使用源码目录中的文件。

旧版手动安装可能位于 `%APPDATA%\qrenderdoc\extensions\renderdoc_fusion_bridge`。如果只使用自动启动流程，可以停用或移除这份旧安装。如果仍需通过扩展菜单为手动打开的窗口提供桥接，请保留它。

## 工具与限制

工具列表如下。

| 用途 | 工具 |
| --- | --- |
| 服务和捕获状态 | `get_backend_status`、`list_instances`、`get_capture_status` |
| 查找、打开和释放抓帧 | `list_captures`、`open_capture`、`release_capture` |
| 查询帧和绘制 | `list_draws`、`get_frame_summary`、`get_draw_call_details`、`get_pipeline_state`、`batch_query` |
| 查询着色器和绑定 | `get_shader_info`、`search_shaders`、`get_bindings`、`get_bound_textures`、`get_cbuffer_data`、`debug_vulkan_bindings` |
| 查询资源 | `get_textures`、`get_buffers`、`get_resources`、`get_texture_info`、`get_texture_data`、`get_buffer_contents` |
| 查询像素和调试 | `pick_pixel`、`get_texture_minmax`、`pixel_history`、`debug_pixel`、`debug_vertex`、`get_post_vs_data`、`get_debug_messages` |
| 单帧诊断与证据 | `diagnose_draw`、`probe_pixels`、`get_descriptor_access`、`read_result` |
| 分析绘制 | `analyze_lighting`、`identify_drawcalls`、`find_draws_by_shader`、`find_draws_by_texture`、`find_draws_by_resource` |
| 查询 GPU 性能 | `enumerate_counters`、`fetch_counters`、`get_action_timings` |
| 导出数据 | `export_buffer`、`export_texture`、`export_mesh`、`export_render_target` |
| 导出绘制包 | `export_drawcall`、`export_to_unity` |
| 访问允许的后端接口 | `list_backend_tools`、`call_backend_tool` |

所有抓帧分析调用都需要本连接的 `capture_id`。顶层工具使用 `event_id`、`resource_id`、`shader_id` 和 `output_path`。原生 GUI 接口使用 `eid`、`rid`、`sid` 和 `dest`。请按工具目录中的参数说明调用，不要混用两套名称。

资源 ID 必须使用字符串，例如 `"ResourceId::30588"`。部分 ID 超过常见客户端的整数精度范围，不能改成 JSON 数字。

### 后端选择

| 场景 | 入口和限制 |
| --- | --- |
| 查询服务或查找 RDC | `get_backend_status`、`list_instances`、`list_captures`；无需先打开抓帧 |
| 基本回放查询 | 两个后端均支持 `list_draws`、`get_pipeline_state`、`get_shader_info` 和 `get_bindings`；返回内容和完整程度不同 |
| 资源查询、像素调试、绘制反查、光照分析、计数器和绘制包导出 | 对应的顶层工具使用 GUI |
| headless 原生能力 | 先调用 `list_backend_tools`，再通过 `call_backend_tool` 调用目录中的工具；其中包含像素历史和调试等能力 |
| 原始缓冲和纹理文件 | `export_buffer`、`export_texture` 支持 GUI 和随包 Headless 进程内导出。DDS 默认保留全部 Mip 与数组切片，PNG/HDR 取第 0 级和第 0 层。旧引擎缺少 outputPath 时不支持指定文件 |
| 绘制后网格 | `export_mesh` 支持两个后端；输出格式不同 |
| headless 渲染目标 | `export_render_target` 复用当前回放进程导出 PNG。只有缺少 outputDir 的旧引擎才使用 CLI 重新打开捕获 |

GUI 专用调用在 headless 捕获句柄上会返回 `UNSUPPORTED_OPERATION`。需要这些能力时，请重新调用 `open_capture` 并指定 `backend="gui"`。工具不会自动切换后端。

### 排查一个 Draw 为什么看不到

新 GUI 的 `open_capture` 回执在 `data.features` 中声明可用方法。三个分析工具分别对应 `draw_diagnostics_v1`、`probe_pixels_v1` 和 `descriptor_access_v1`。旧窗口缺这些特性时继续用 `get_bindings`、`pick_pixel` 和 `pixel_history`。以下示例使用项目 Vulkan 样本的事件和像素坐标；换抓帧时替换实际值。

先用 `diagnose_draw` 检查覆盖和测试结果。省略 `points` 时只看目标及状态。多个可能目标会返回 `needs_target`，用 `resource_id`、`color_slot` 和子资源进一步指定。

```json
{"capture_id":"当前连接的 GUI 句柄","event_id":11,"color_slot":0,"points":[{"x":250,"y":250},{"x":100,"y":100}],"observation_event_id":12,"view":"brief","retain":true}
```

看 `data.data.samples` 中的失败标记、通道变化和 `next_change_eid`。观察终点只追踪同一资源和子资源；后续改写不等于完全覆盖。没有片元记录不能断定被剔除。需要图时额外传 `overlays`，从 `drawcall`、`wireframe`、`depth`、`stencil`、`backface_cull`、`viewport_scissor` 选最多两种。仅支持单采样、非数组 2D 颜色目标的基础层。检查每张 PNG 的 `status` 及路径；缺附件或图生成失败时仍可读取其他证据。

已知纹理和位置时用 `probe_pixels`，一次读 1–8 个点，原点是所选 mip 左上角。MSAA 必须指定 `sample`。需要原始片元时传 `view:"full"`：

```json
{"capture_id":"当前连接的 GUI 句柄","event_id":11,"resource_id":"ResourceId::130","points":[{"x":250,"y":250},{"x":100,"y":100}],"view":"full","limit":100}
```

逐点检查 `pixel_history.next_offset`，续页只传仍有记录的点，在该点内设置 `offset`，顶层传 `include:["history"]` 和上一页的 `expected_epoch`（取 `data.data.replay_epoch`）。每点最多 1000 条，每包最多请求 2000 条。遇到 `STALE_EVIDENCE` 从第一页重新查询。检查 `errors`、`missing`、`pending_indices` 和 `conflicts`，不能把失败或未读完的点当成没有变化。

用 `get_descriptor_access` 按事件、阶段、类别或槽位查看描述符，例如 `event_id:11, stage:"ps", category:"srv"`。先按 `next_offset` 读完当前窗口，再按 `next_scan_offset` 换窗口并重置页偏移。当前版本没有经验证的动态反馈通路，`evidence:"observed"` 会返回 `unsupported`。绑定和静态反射不能证明某个像素采样过该资源。

### 先读摘要，再展开证据

上述三个分析工具和 GUI 的 `get_bindings` 可传 `view`（`brief`、`standard`、`full`）及 `fields`，如 `["state","io"]`。默认绑定查询保留原结果。摘要省略项看 `omitted_fields`、`omitted_rows`；要逐行分析请使用 full。只有 `get_bindings` 与 `get_descriptor_access` 支持作为这些新查询的批量子项。

单独调用时传 `retain:true`，若回执有 `meta.result_ref`，可在同一连接和句柄用 `read_result` 取回已采集的页，不触发回放：

```json
{"capture_id":"同一 GUI 句柄","result_ref":"刚才的 meta.result_ref","fields":["samples","fragments"],"offset":0,"limit":16}
```

该示例读取上方绘制诊断。明细在 `data.payload`，快照内部页码在 `data.pages`。快照不是当前窗口的实时状态。有效期 10 分钟，单条最多 2 MiB，释放句柄、断连、已知回放代次变化或容量淘汰后不可再读。未采集模块返回 `NOT_CAPTURED`，失效引用返回 `RESULT_NOT_FOUND`。

### 已知绘制时，一次读出绑定和纹理

对 GUI 抓帧调用 `get_bindings`，可选 `texture_stages`，例如：

```json
{"capture_id":"当前连接的 GUI 句柄","event_id":1828,"texture_stages":"auto"}
```

`auto` 查询已绑定的 PS / CS；输入纹理或输出 UAV 列表被截断时展开全部已绑定阶段。深度回溯可直接指定 `all`。省略该项仍返回原绑定包。多个事件可作为 `batch_query` 的独立子项，子项只传 event_id 和 texture_stages。

检查 `data.result.data.stage_textures` 中每个阶段的 `complete` 和 `errors`；字段缺失时用 `get_bound_textures` 补查，不当成空绑定。Headless 保持原来的声明查询，不支持此选项。

### 查纹理上一次可能的写入

先在 `list_backend_tools` 中确认 GUI 的 `inspect_texture_usage` 支持 `timeline_only`。把上一条查询得到的实际纹理 ID 交给 `call_backend_tool`：

```json
{"capture_id":"当前连接的 GUI 句柄","tool_name":"inspect_texture_usage","arguments":{"rid":"ResourceId::260951","eid_max":1827,"timeline_only":true,"offset":0,"limit":128}}
```

轻量时间线可查纹理和缓冲，保留计算、复制、清除等非 Draw 访问，省去定位事件获取槽位的步骤。保持范围不变，按 `data.data.next_offset` 翻页到 null；每一项是一条访问，同一事件可有多项。旧窗口没有此字段时检查 `data.meta.truncated`，不要把截断当作查完。多个资源可以在同一批里查询，各自独立翻页。

读记录的 `version_eid` 只表示该资源上一次可能的写入。是否修改了目标子资源或像素，还要核对绑定、像素历史和后续覆盖。

### 不知道事件编号时，先搜着色器

用新桥接打开 GUI 抓帧后，调用顶层 `search_shaders`。例如，在 EID 1200 到 1800 之间查找包含 `sample_c` 的像素着色器：

```json
{"capture_id":"当前连接的捕获句柄","stage":"ps","pattern":"sample_c","eid_min":1200,"eid_max":1800,"scan_limit":128,"limit":8,"context_lines":1}
```

- 每次指定一个阶段。图形阶段查 Draw，`cs` 查 Dispatch。按行匹配反汇编中的字面文本（忽略大小写，1–128 字符，不能全是空白），不搜索源码。
- 每页最多检查 `scan_limit` 个事件（默认 128，上限 512），遇到 `limit` 个命中变体即停止（默认 8，上限 32）。冷回放耗时较长时，缩小范围或降低 `scan_limit`。
- 读取 `data.data.items`。同一页内相同管线、Shader ID、阶段、入口及反汇编目标共用一个结果；无法确认身份时逐事件返回。每项带代表 `eid`、`shader_id`、首个命中行 `line` 和匹配行数 `matching_lines`。`context_lines` 指定前后各取 0–2 行，默认 1。长行会标记 `clipped`。
- 即使本页没有命中，只要 `next_after_eid` 非空，就把它作为下一次的 `after_eid`，其他条件不变。跨页可能再次出现同一变体。读到末页且所有页 `errors` 均为空，才算查完。
- 用 `get_shader_info` 核对代码：`event_id` 传代表 EID，`mode` 用 `disasm`，`offset` 传 `line - 1`。需要图形 Shader 的其他绘制时再用 `find_draws_by_shader`，它按 ID 和阶段匹配，不限定管线变体。

两个查询按需复用当前 GUI 回放的事件绑定。只有需要代码时才反汇编，文本缓存每个回放最多 64 MiB，按最近使用顺序淘汰。重新加载或在 GUI 替换着色器会使缓存失效。`data.meta.replay_seeks` 统计本页为读取候选而定位事件的次数，不计恢复原事件；`disassemblies` 统计反汇编尝试次数。已知单个 EID 可直接查询，无需先建索引。

旧窗口没有新方法时，请打开加载了新版桥接的新窗口。Headless 使用 `list_backend_tools` 确认是否有同名原生搜索，再通过 `call_backend_tool` 按实际参数调用；原生返回结构与上述 GUI 接口不同。

### 调用示例

以下示例中的 `capture_id` 和事件编号需要替换为当前抓帧的实际值。先通过 `list_draws` 获取事件编号。

调用 `get_shader_info`，读取顶点着色器的前 100 行反汇编：

```json
{"capture_id":"当前连接的捕获句柄","event_id":120,"stage":"vs","mode":"disasm","offset":0,"max_lines":100}
```

调用 `identify_drawcalls`，比较一个绘制前后的颜色数据。此示例将像素数上限设为 4,194,304，可容纳 1920 × 1080 的目标：

```json
{"capture_id":"当前连接的捕获句柄","eid_min":120,"eid_max":120,"include_diff":true,"max_pixels":4194304}
```

以下导出默认保留文件路径和字节数，`sha256` 为 `null`。需要文件指纹的调用方请显式传入 `"compute_hash": true`。

| 导出 | 指纹位置 |
| --- | --- |
| 两种后端的 `export_buffer`、Headless 的 `export_texture` | 文件记录的 `sha256` |
| Headless 的 `export_render_target` | `files[0].sha256` |
| GUI 的 `export_drawcall`、`export_to_unity` | `manifest.json` 的 `assets[].sha256`，默认不为计算摘要重新读取各文件 |
| GUI 的 `export_mesh`（Post-VS） | `manifest.json` 的 `buffers[].sha256` |

GUI 桥接的原始纹理接口 `export_texture_raw` 也支持该开关。它与导出 PNG、HDR 或 DDS 的 GUI `export_texture` 不同。Headless 的 OBJ 网格导出不支持计算指纹。

例如，导出缓冲并计算文件的 SHA-256：

```json
{"capture_id":"当前连接的捕获句柄","event_id":120,"resource_id":"ResourceId::30588","compute_hash":true}
```

调用 `export_to_unity`，将一个绘制导出到新目录：

```json
{"capture_id":"当前连接的捕获句柄","event_id":120,"output_path":"C:/Exports/draw-120"}
```

输出目录必须尚不存在。省略 `output_path` 时，程序在默认输出目录下分配新路径。导出后先检查结果中的 `complete`、`errors` 和 `warnings`，再查看 `manifest.json`。

`list_captures` 列出指定目录中的 RDC 文件，使用 `offset` 和 `limit` 分页，不递归扫描。它不需要捕获句柄。`list_instances` 的 `instances` 列出当前服务的回放后端，`recoverable_gui_windows` 列出可重新接入的旧窗口。`open_capture` 打开已有 RDC，不启动游戏或创建新抓帧。`mode="code"` 不会从机器码还原原始高级着色器源码。

### 数据范围和错误处理

- `get_shader_info` 在 GUI 中支持 `reflect`、`disasm`、`source` 和 `code`。文本用 `offset` 和 `max_lines` 分页，结果报告是否截断。缺少调试源码时，`source` 不会生成虚构源码。
- 资源列表和像素历史用 `offset`、`limit` 分页。原始字节以 Base64 返回。纹理字节默认最多返回 4 KiB，最高 1 MiB；原生回放仍会先读取所选子资源。3D 纹理读取整个 mip 层，不能只读取一个深度切片。
- `debug_pixel` 和 `debug_vertex` 用 `max_steps` 限制返回的调试步数。结果报告调试是否完成以及数据是否截断。指定像素没有着色器调用，或回放 API 不支持调试时，调用会报错。
- `analyze_lighting` 读取着色器、绑定和常量证据。光照模型和纹理用途是启发式判断，不是已验证的场景语义。
- `identify_drawcalls` 可比较每个绘制前后的颜色数据，并返回变化像素数和包围框。颜色没有变化不代表没有几何体。压缩格式、数组纹理和多重采样等不支持的情况会逐项报告。默认每次分析 16 个绘制，并限制纹理像素数。
- 着色器和资源反查返回实际绘制事件。着色器扫描达到上限时返回 `next_after_eid`；下一次调用将它传入 `after_eid`。
- 性能计数器来自回放设备。`get_action_timings` 使用 GPU Duration 计数器。设备不支持时返回错误，不用零值代替真实测量。
- Windows 上的 D3D12 计数器要求启用系统开发者模式。检测到该设置未启用时，调用会说明原因，不执行计数器回放。Fusion 不修改这个系统设置。原生回放发生致命错误时，捕获句柄失效；请重新打开抓帧。
- 绘制包包含完整着色器文本、纹理、管线状态、可用网格和 `manifest.json`。先检查 `complete`、`errors` 和 `warnings`。部分文件导出成功不代表整个包完整。
- Unity 包包含 OBJ、纹理、材质映射建议和 Editor 导入脚本。将包复制到 Unity 的 `Assets` 下，检查 `material.json`，再执行包内说明指定的菜单。它不恢复原始材质、骨骼、动画或场景。
- GUI 可读取实际资源绑定和常量缓冲值。
- 附带 headless 引擎的部分绑定结果只表示声明，不能当作实际纹理绑定。它不支持常量值读取。
- `export_mesh` 导出 GPU 变换后的数据。绘制包优先导出捕获的顶点输入；没有位置输入时可回退到绘制后的位置预览。请检查网格的坐标说明和 UV 限制。这些数据都不等于原始骨骼模型。
- 原生接口只开放工具目录中允许的操作。会绕过本服务捕获生命周期管理的操作被阻止。
- 普通安装默认将输出写入 `%LOCALAPPDATA%\RenderDocMCPFusion\artifacts`。源码运行默认写入项目的 `artifacts` 目录。程序不覆盖已有文件。
- 超出内联大小限制的响应会完整写入 JSON 文件，并返回文件大小及 SHA256。

计数器前置检查失败时，返回错误详情中的 `developer_mode_required`，现有回放仍可继续查询。若系统设置无法读取，程序不会假定它已启用；后续原生致命错误仍会使句柄失效。

## 项目文件与输出

运行时输出按需创建。`artifacts/` 用于源码运行时的导出文件和大型响应；它不需要预先存在。`artifacts/`、`/tests/`、构建目录和本地运行状态均由 Git 忽略。清理生成文件后，后续调用可以重新创建所需的输出目录。

## 常用环境变量

| 变量 | 用途 |
| --- | --- |
| `RENDERDOC_FUSION_RENDERDOC` | 指定 `qrenderdoc.exe` 路径 |
| `RENDERDOC_FUSION_GUI_AUTOSTART` | 控制 GUI 自动启动 |
| `RENDERDOC_FUSION_GUI_VISIBLE` | 控制 GUI 窗口可见性 |
| `RENDERDOC_FUSION_GUI_START_TIMEOUT` | 设置 GUI 启动等待时间，单位为秒 |
| `RENDERDOC_FUSION_OUTPUT_DIR` | 指定输出目录 |
| `RENDERDOC_FUSION_SERVICE_DIR` | 指定共享服务的状态和缓存目录 |

## 许可证

本项目采用 [MIT 许可证](LICENSE)。第三方组件保留各自的版权声明和许可证。

## 鸣谢

感谢以下开源项目及其贡献者：

- [RenderDoc](https://github.com/baldurk/renderdoc)：提供图形捕获、回放和调试能力。
- [JiaboLi-GitHub/renderdoc-mcp](https://github.com/JiaboLi-GitHub/renderdoc-mcp)：为 headless 引擎提供参考。
- [Hengle/RenderDocMCP2](https://github.com/Hengle/RenderDocMCP2)：为查询和导出功能提供参考。
- [stb](https://github.com/nothings/stb)：提供 headless 引擎使用的 `stb_image` 和 `stb_image_write` 图像读写库。
