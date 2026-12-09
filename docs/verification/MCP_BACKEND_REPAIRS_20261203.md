# 本机 MCP 后端修复与复验

2026-12-03 根据[全量核验的失败项](DSH_MCP_FULL_20261203.md)，修复本机已登记的 SolidWorks、Office COM 和 ComfyUI FL 服务。以下业务测试均在专用零件、临时文档或独立 ComfyUI 数据目录进行。原始记录位于本机 `data/local-mcp/verification/mcp-repairs-20261203/`。

## 修复与实际调用

| 工具 | 变更 | 修复后实测 |
| --- | --- | --- |
| SolidWorks `delete_equation` | 删除后重新读取方程，区分删除结果与模型重建结果，避免把已删除报告为失败 | 原生 MCP 与 DSH Web 经核心各删除首、中、末项并读回，也拒绝越界索引。重建返回失败或抛异常另用故障注入覆盖 |
| SolidWorks `measure` | 省略 COM 未提供的测量字段，保留合法的数值零 | 两条路径均读到面积 600 mm²、周长 100 mm、顶点距离 30 mm、平行面间距 5 mm 及夹角 0°。特定同面顶点组合在原生 COM 没有任何可用量，工具返回空对象 |
| Office COM `word_replace` | 修正 Word 后期绑定调用的替换参数 | 两条路径各测试多处匹配、零匹配、替换为空、区分大小写和通配符。独立解压保存的 10 份 DOCX 核对了正文 |
| Office COM `office_status` | 显式解码探针输出，分别保留各应用的结果 | 两条路径均查到 Word、Excel、PowerPoint 可用，三个 WPS 探针各自返回不可用。另覆盖子进程超时、异常退出和损坏输出 |
| FL `get_execution_history`、`view_output_image`、`delete_queue_items` | 使用所配置的 ComfyUI 服务地址 | 在独立的 8188 和 50781 端口分别用原生 MCP 与 DSH Web 测试。核对实际收到的请求、删除的合成条目和原始 MCP 返回的图片 |
| FL `custom_nodes_git_status`、`custom_nodes_git_diff`、`custom_nodes_validate_pack` | 子进程与 MCP 的标准输入隔离，差异查询从目标仓库运行 | 同一组四种配置均读回预置变更及实际编译产物。六项 FL 工具共 24 次业务检查，相关回归测试 14 项通过 |

SolidWorks 两条路径各 24 次业务调用，另有 9 项回归。重新列出服务工具后，SolidWorks 的 86 项、Office COM 的 9 项和 FL 的 136 项定义均与核心原登记一致。原始 JSON 明细保留在本机私有目录 `data/local-mcp/verification/mcp-repairs-20261203/`（`solidworks.json`、`office.json`、`fl-backend.json`，不纳入公开仓库）。

## 原权限与按需注入

在本机已安装的 DSH 0.2.2-rc.2 上，Web 240/240 项、headless 86/86 项通过逐条定义及合成调用核验。按原工具名对照原宿主的 `allow`、`ask`、`deny`，978 组结果一致。两端各跑六步会话，重复搜索同一页没有增加工具目录消息，换页撤下旧的五项并加入新的五项，两端各有三条请求头记录。该测试使用本地固定模型事件和回显服务，未测供应商缓存命中率或计费。核心的 23 项 Python 测试及仓库 DSH Cordis 测试通过（命令与逐项结果保留于本机私有 `data/local-mcp/verification/mcp-repairs-20261203/core-regression.json`）。

## ComfyUI 画布

原启动器只在进程启动时查找前端。实测先启动 MCP、后连接前端，同一进程两次请求选中节点均返回 `requires_browser_bridge`，前端收到零次请求。修复后首次需要画布时才查找会话，唯一会话可在同一进程内接收连续调用。多个会话或同一会话被另一个标签页接管时，自动选择会报告歧义；显式会话选择保留原语义。真实 HTTP/WebSocket 桥与测试协议客户端完成 23 项断言，另有 52 项回归通过，136 项工具定义逐条一致（迟连接与会话隔离记录保留于本机私有 `data/local-mcp/verification/mcp-repairs-20261203/fl-late-connect.json`）。

独立 ComfyUI 0.43.0 实例通过原生工作流存储 API 保存两节点一条连线的 `LoadImage → SaveImage` 工作流。使用独立请求从磁盘重读，图结构逐项一致。根据重读的图提交 CPU 执行，输出 PNG 的 32 × 24 个像素与输入逐一相同（存储与执行记录保留于本机私有 `data/local-mcp/verification/mcp-repairs-20261203/canvas-storage.json`）。

本机 HTTP 客户端读取专用测试页得到 200 和 HTML，受管 Chrome 打开和重新加载同一页面均返回 HTTP 403。同一时段浏览器桥记录零个前端会话。自动审批曾以 `blocked by policy` 拒绝使用临时配置和调试端口启动 Chrome。上轮 59 项依赖活动画布的工具仍待实际浏览器验收。外部搜索及 Manager 操作的依赖，以及在线视觉模型接收图片的情况，仍以上轮记录为准。

## 本机部署与恢复

- SolidWorks MCP 2.4.1 的可重装补丁在 `<LOCAL_PATCH_DIR>\solidworks-mcp\measure-equations-2.4.1.patch`，同目录 README 记有重装方式。已在服务目录验证反向应用检查通过。
- Office COM 使用 `<LOCAL_MCP_DIR>\office-com-mcp\office_com_mcp.py`。修复前的文件保存在 `<EXPERIENCE_CORE_HOME>\backups\integration\office-com-repairs-20261203T104212Z\office_com_mcp.py`。
- FL 插件位于 `<COMFYUI_ROOT>\custom_nodes\ComfyUI_FL-MCP`。本机提交 `4132b5e` 修复地址与子进程，`9d58bdd` 修复画布迟连接。独立启动器 `<LOCAL_MCP_DIR>\comfyui-mcp\flmcp_launch.py` 已更新，本机私有旧版备份（`data/local-mcp/verification/mcp-repairs-20261203/fl-launcher-before-late-connect.py.bak`）可用于恢复。已在运行的生产服务下次启动时加载新版桥和 stdio。旧桥缺少区分标签页的信息时，新版自动连接会提示原因。
