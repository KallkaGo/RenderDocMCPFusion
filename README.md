# RenderDoc MCP Fusion

让 AI 通过 MCP 分析本机已有的 RenderDoc 抓帧（`.rdc`）。你可以排查绘制和像素问题、查看着色器与资源绑定、测量 GPU 耗时，或导出网格、纹理和 Unity 导入包。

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

<details>
<summary>查看 Fusion 0.1.0 的 50 个 MCP 工具</summary>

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

</details>

- **共享抓帧**：多个客户端共用本地服务。每个连接都要通过 `open_capture` 获取自己的 `capture_id`。重连或遇到 `SESSION_LOST` 时重新打开抓帧。
- **选择窗口**：若同一抓帧有多个匹配窗口，用 `list_instances` 查看窗口，再指定 `window_id` 打开。
- **性能计数器**：可用的计数器取决于回放设备。读取 D3D12 计数器需要启用开发者模式。
- **导出文件**：默认写入 `%LOCALAPPDATA%\RenderDocMCPFusion\artifacts`，可用 `RENDERDOC_FUSION_OUTPUT_DIR` 更改。指定输出路径时请使用新路径，程序不会覆盖已有文件。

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
