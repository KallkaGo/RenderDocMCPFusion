# RenderDoc MCP Fusion

让 AI 分析本机已有的 RenderDoc 抓帧（`.rdc`）。Fusion 0.1.0 提供 [51 个 MCP 工具](#工具与输出)，可以排查绘制和像素问题、查看着色器与资源绑定、测量 GPU 耗时，或导出网格、纹理和 Unity 导入包。

## 快速开始

需要 Windows x64 桌面环境、Python 3.11+、支持本地 stdio 的 MCP 客户端，以及能回放目标抓帧的 GPU 和驱动。使用 GUI 模式还需安装 RenderDoc（已适配 1.46）。

在项目根目录安装并生成客户端配置：

```powershell
python -m pip install .
python -m renderdoc_mcp_fusion --print-config
```

- **JSON 配置**：将输出的 `rdc-fusion` 条目添加到客户端的 `mcpServers` 中，保留其他服务。
- **[CC Switch](https://github.com/farion1231/cc-switch/blob/main/docs/user-manual/zh/3-extensions/3.1-mcp.md)**：新增 `stdio` 服务，ID 填 `rdc-fusion`，只粘贴包含 `command` 和 `args` 的内层对象，再同步到目标客户端。

重新连接 MCP，客户端会自动启动或接入本地共享服务。把下面的路径换成你的抓帧绝对路径，直接问 AI：

> 用 rdc-fusion 打开 `C:/Captures/scene.rdc`，列出前 10 次绘制的事件编号和名称，再比较前两次绘制的管线状态。

## 回放模式

| `open_capture` 的 `backend` | 适用场景 |
| --- | --- |
| `auto`（默认） | 优先复用匹配的 RenderDoc 窗口或自动启动 GUI；两者都不可用时才选用 headless。 |
| `gui` | 排查绘制、调试像素、查看实际绑定、读取性能计数器或导出 Unity 包。自动启动时会加载桥接，无需手动启用扩展。 |
| `headless` | 用随包引擎（v0.3.0）无窗口回放，查询绘制、管线和着色器，或导出纹理和网格。绑定查询只返回声明。 |

如果 RenderDoc 安装在非默认位置，请将 `RENDERDOC_FUSION_RENDERDOC` 设为 `qrenderdoc.exe` 的完整路径。GUI 启动或查询失败后不会自动切换后端。

## 工具与输出

可以直接向 AI 描述问题，不必记住工具名。下表中，**通用**表示 GUI 和 headless 都支持，但返回的细节可能不同。

### 打开抓帧与定位绘制

| 任务 | 用哪个工具 | 模式 |
| --- | --- | --- |
| 查找抓帧 | `list_captures` 列出指定目录下的 RDC 文件 | 无需回放 |
| 检查服务和窗口 | `get_backend_status` 查看服务状态，`list_instances` 列出回放实例和可复用窗口 | 无需回放 |
| 管理抓帧 | `open_capture` 打开文件，`get_capture_status` 确认状态，`release_capture` 释放当前连接的句柄 | 通用 |
| 找到绘制事件 | `get_frame_summary` 查看一帧中的渲染 Pass，`list_draws` 列出事件和编号 | 通用 |
| 查看管线 | `get_pipeline_state` 读取指定事件的管线状态 | 通用 |
| 判断哪次绘制改变了画面 | `identify_drawcalls` 比较绘制前后的渲染目标，`get_draw_call_details` 查看单次绘制及其绑定 | GUI |
| 批量查询 | `batch_query` 一次执行多项只读查询 | 通用 |
| 使用后端原生功能 | `list_backend_tools` 列出可用接口，`call_backend_tool` 调用其中一项 | 通用 |

每个连接都要获取自己的 `capture_id`。同一抓帧有多个匹配窗口时，用 `window_id` 指定窗口。重连或遇到 `SESSION_LOST` 时重新打开抓帧。

### 着色器、纹理与缓冲区

| 任务 | 用哪个工具 | 模式 |
| --- | --- | --- |
| 查看着色器 | `get_shader_info` 读取反射信息或反汇编；GUI 还可读取抓帧中包含的源码 | 通用 |
| 从代码找到绘制 | `search_shaders` 搜索反汇编文本，`find_draws_by_shader` 按着色器 ID 反查绘制 | GUI |
| 查看资源绑定 | `get_bindings` 查看实际绑定（GUI）或资源声明（headless） | 通用 |
| 检查着色器输入 | `get_bound_textures` 查看各阶段绑定的纹理，`get_cbuffer_data` 读取常量缓冲区的值 | GUI |
| 检查描述符 | `get_descriptor_access` 查看槽位对应的资源，`debug_vulkan_bindings` 检查 Vulkan 绑定。仅凭绑定不能确定某个像素实际采样了哪张纹理 | GUI |
| 排查光照 | `analyze_lighting` 根据着色器和常量推断光照模型与纹理用途 | GUI |
| 浏览资源 | `get_resources` 列出资源，`get_textures` 和 `get_buffers` 分别列出纹理和缓冲区 | 通用 |
| 检查纹理 | `get_texture_info` 查看尺寸和格式，`get_texture_minmax` 查看各通道的取值范围 | 通用 |
| 查找使用某个资源的绘制 | `find_draws_by_texture` 按纹理查找，`find_draws_by_resource` 按资源查找 | 通用 |
| 读取原始数据 | `get_texture_data` 读取纹理字节，`get_buffer_contents` 读取缓冲区片段 | GUI |

### 绘制诊断与像素调试

| 任务 | 用哪个工具 | 模式 |
| --- | --- | --- |
| 排查绘制未显示的原因 | `diagnose_draw` 检查输出目标、像素覆盖以及深度和模板测试结果 | GUI |
| 追踪一个像素 | `pick_pixel` 读取像素值，`pixel_history` 查看修改历史和测试失败记录 | GUI |
| 比较多个位置 | `probe_pixels` 一次读取多个点的像素值和修改历史 | GUI |
| 跟踪着色器执行 | `debug_pixel` 调试像素着色器，`debug_vertex` 调试顶点着色器 | GUI |
| 检查顶点变换 | `get_post_vs_data` 查看变换后网格的拓扑和缓冲区布局 | GUI |
| 查看调试消息 | `get_debug_messages` 读取抓帧中的调试和验证消息 | 通用 |
| 展开已保存的结果 | `read_result` 读取当前抓帧句柄下已保留的查询明细，无需重新回放 | GUI |

#### 一次比较多个像素

`probe_pixels` 一次读取同一纹理的 1–8 个点，坐标原点是所选 Mip 级别的左上角。多重采样纹理还需指定 `sample`。只看颜色时传 `"include": ["pick"]`，跳过历史查询。要查看每次写入的原始记录，用 `"view": "full"`：

```json
{
  "capture_id": "当前连接的 GUI 句柄",
  "event_id": 11,
  "resource_id": "ResourceId::130",
  "points": [{"x": 250, "y": 250}, {"x": 100, "y": 100}],
  "view": "full",
  "limit": 100
}
```

- **读取结果**：在 `data.data.samples` 中逐点检查 `pixel_history.next_offset`。若响应中有 `data.artifact`，从该 JSON 文件读取完整结果。检查 `errors`、`missing`、`pending_indices` 和各点的 `conflicts`，不要把查询失败或未查完当成没有变化。
- **继续翻页**：只保留未读完的点，把各自的 `next_offset` 填入点内的 `offset`，并在顶层传 `"include": ["history"]` 和 `expected_epoch`（上次返回的 `data.data.replay_epoch`）。每点最多请求 1000 条，每次合计最多 2000 条。遇到 `STALE_EVIDENCE` 时从第一页重查。

同一轮 GUI 回放中，`probe_pixels` 和 `pixel_history` 按事件、资源、子资源、类型解释和坐标复用像素历史。历史按 100 条分块，命中缓存时只解码所需的块；核对取色结果时还会读取最后一块。`probe_pixels` 返回的 `data.data.stats` 中，`history_hits` 是缓存命中次数，`history_calls` 是原生查询次数。

每个 GUI 回放最多缓存 256 个点，按压缩前大小计算，合计上限 16 MiB，单点上限 2 MiB。超出单点上限仍会返回当前页，但续页可能需要重新查询。RenderDoc 的 `PixelHistory` 一次返回一个点的完整历史，因此缓存上限不是进程内存上限。

### GPU 性能与导出

| 任务 | 用哪个工具 | 模式 |
| --- | --- | --- |
| 找出耗时较长的事件 | `get_action_timings` 读取各事件的 GPU 耗时 | GUI |
| 测量 GPU 指标 | `enumerate_counters` 列出设备支持的计数器，`fetch_counters` 读取数值和单位 | GUI |
| 导出单项资源 | `export_texture` 保存纹理，`export_buffer` 保存缓冲区，`export_mesh` 保存变换后的网格 | 通用 |
| 批量导出纹理 | `export_textures` 一次定位到指定事件，按顺序保存 1–8 项 | GUI |
| 导出渲染目标 | `export_render_target` 将指定颜色目标保存为 PNG | headless |
| 导出一次绘制 | `export_drawcall` 打包着色器、纹理、管线状态和可用网格 | GUI |
| 导入 Unity | `export_to_unity` 生成包含 OBJ、纹理和编辑器导入脚本的资源包 | GUI |

读取 D3D12 性能计数器需要启用 Windows 开发者模式。未指定路径时，导出文件默认写入 `%LOCALAPPDATA%\RenderDocMCPFusion\artifacts`，可用 `RENDERDOC_FUSION_OUTPUT_DIR` 更改。程序不会覆盖已有文件。

#### 批量导出同一事件的纹理

如果 `open_capture` 返回的 `data.features` 包含 `export_textures_v1`，可调用 `export_textures` 导出多张纹理，也可以像下面这样把同一张纹理存成两种格式。写入文件的项要指定尚不存在的绝对文件路径，路径不能重复，扩展名须与格式一致。

```json
{
  "capture_id": "当前连接的 GUI 句柄",
  "event_id": 11,
  "items": [
    {"resource_id": "ResourceId::97", "format": "PNG", "output_path": "C:/Exports/97.png"},
    {"resource_id": "ResourceId::97", "format": "DDS", "output_path": "C:/Exports/97.dds"}
  ]
}
```

每批只定位一次事件，再依次调用 RenderDoc 的 `SaveTexture`。与单张导出一样，DDS 保留全部 Mip 级别和数组切片，PNG 和 HDR 只取第 0 级、第 0 层。响应不含图像数据，`data.data.items` 按输入顺序返回 `rid`、`format` 和 `path`，定位次数见 `data.meta.replay_seeks`。

**只需要预览时**，Windows GUI 若声明 `export_textures_memory_v1`，可把上例第一项换成 `{"resource_id":"ResourceId::97","format":"TGA","preview_id":"<32 位小写十六进制随机串>"}`。RenderDoc 直接把第 0 级、第 0 层（含 Alpha）写入本机管道，不产生 TGA 文件。可与 DDS 文件同批请求。

每张图使用新的 `preview_id`（如 `secrets.token_hex(16)`）。调用前，客户端先创建单实例、拒绝远程连接的入站字节管道 `\\.\pipe\rdc-preview-<preview_id>`，在请求期间并行读取至写端关闭。回执以 `preview_id` 代替 `path`。整批成功并核对回放版本、各项顺序和 ID 后再使用图像，失败则丢弃并关闭管道。

需要 TGA 文件时，`export_textures_tga_v1` 支持 `"format": "TGA"` 和对应的 `.tga` 路径。TGA 和 PNG 的层级和 Alpha 设置相同。TGA 只走 GUI 的 `export_textures`，单张也可传一项；没有该特性时选 PNG。

Fusion 先暂存并核对全部文件，再逐个移到目标路径。任一项失败，整批调用报错。如果其他进程在此期间抢占了目标路径，已移到目标目录的文件可能仍在，重试前请检查输出目录。

请单独调用 `export_textures`，不能嵌入 `batch_query` 或 `call_backend_tool`。headless 和缺少该特性的旧 GUI 窗口会返回 `UNSUPPORTED_OPERATION`，可改用 `export_texture` 逐张导出。

## 更新

1. 等任务结束，在所有客户端断开 Fusion。最后一个连接器退出 60 秒后，共享服务会开始关闭。
2. 用 `python -m renderdoc_mcp_fusion.shared_service status` 查看状态。若服务仍在运行且确认无人使用，可执行 `python -m renderdoc_mcp_fusion.shared_service stop`。
3. 服务退出后，在新版项目根目录用原 Python 环境运行 `python -m pip install .`，然后重新连接 MCP。
4. 旧 RenderDoc 窗口仍使用原桥接。如需新版桥接，关闭对应旧窗口，再通过 Fusion 打开抓帧。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。第三方组件保留各自的版权声明和许可证。

## 鸣谢

感谢以下开源项目及其贡献者：

- [RenderDoc](https://github.com/baldurk/renderdoc)：提供图形捕获、回放和调试能力。
- [JiaboLi-GitHub/renderdoc-mcp](https://github.com/JiaboLi-GitHub/renderdoc-mcp)：为 headless 引擎提供参考。
- [Hengle/RenderDocMCP2](https://github.com/Hengle/RenderDocMCP2)：为查询和导出功能提供参考。
- [stb](https://github.com/nothings/stb)：提供 headless 引擎使用的 `stb_image` 和 `stb_image_write` 图像读写库。
