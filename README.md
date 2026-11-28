# SolidWorks CAD MCP

把 **SolidWorks** 通过 COM 接口变成一个 **MCP（Model Context Protocol）服务端**，让 AI 直接在你的电脑上建三维零件：草图 → 拉伸/切除 → 阵列 → 倒角 → 出工程图 → 导出 STEP/STL/PDF。

不是"生成代码让你自己跑"，是 AI 拿到工具后**真的操作 SolidWorks 窗口建模**，每一步都回读体积/特征数与理论值对账。

- 34 个工具，覆盖建模全链路（含旋转体、偏移基准面、草图圆弧）
- 纯 Windows + COM，不需要 SolidWorks 插件、不需要联网
- 服务端只有一个 Python 进程，常驻复用 COM 连接（冷启动 60~120s 只付一次）
- 已实测：按机械图纸从零建出一台 42 步进电机（机身 42.3×42.3×37、Ø22 止口、Ø5 D 形轴、4-M3、PH-6P 接线座），体积 68,052.38 mm³ 与理论值逐项吻合

---

## 1. 环境要求

| 项 | 要求 |
|---|---|
| 操作系统 | Windows 10/11（COM 依赖，Linux/macOS 不适用） |
| SolidWorks | 2018 及以上，已在本机可正常启动 |
| Python | 3.9+（推荐 3.10~3.12），需与 SolidWorks 同为 **64 位** |
| 依赖 | `pywin32`（安装脚本会自动装） |
| 客户端 | 任何支持 MCP 的客户端：WorkBuddy / Claude Desktop / Cursor / Cline 等 |

> SolidWorks 必须是**已激活可交互**的完整版。教育版、查看器（eDrawings）、未激活状态无法通过 COM 建模。

---

## 2. 安装

### 2.1 一键安装（推荐，Windows PowerShell）

```powershell
git clone https://github.com/uuuconfig/solidworks-cad-mcp.git
cd solidworks-cad-mcp
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

脚本会依次完成：

1. 找到 64 位 Python，在仓库内建 `.venv`（不污染系统环境）
2. 装 `pywin32`
3. 自动探测 `SLDWORKS.exe` 路径
4. 把 MCP 配置**合并**写进已检测到的客户端配置（`~/.workbuddy/mcp.json`、Claude Desktop、Cursor）
5. 起一次服务端做自检，打印 `tools: 31`

可选参数：

```powershell
.\install.ps1 -Python "C:\Python312\python.exe"     # 指定解释器
.\install.ps1 -SwExe "D:\SW2023\SLDWORKS.exe"       # 指定 SolidWorks
.\install.ps1 -Client workbuddy                     # 只写指定客户端
.\install.ps1 -NoWrite                              # 只装依赖，不写配置
```

### 2.2 手动配置

先装依赖：

```powershell
py -3 -m pip install pywin32
```

再往客户端配置里加一段（`<仓库绝对路径>` 换成你的实际路径，**反斜杠要写成 `\\`**）：

```json
{
  "mcpServers": {
    "solidworks-cad": {
      "command": "C:\\path\\to\\solidworks-cad-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\solidworks-cad-mcp\\mcp\\sw_mcp_server.py"],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "SW_STATE_DIR": "C:\\path\\to\\solidworks-cad-mcp\\.state",
        "SW_OUT_DIR": "C:\\path\\to\\solidworks-cad-mcp\\output"
      }
    }
  }
}
```

配置位置参考：

| 客户端 | 配置文件 |
|---|---|
| WorkBuddy | `C:\Users\<你>\.workbuddy\mcp.json` |
| Claude Desktop | `%APPDATA%\Claude\claude_desktop_config.json` |
| Cursor | `%USERPROFILE%\.cursor\mcp.json` |

改完**重启客户端**（MCP 只在启动时读取配置）。

### 2.3 让 AI 自己装

把仓库链接丢给电脑上的 AI，让它读仓库根的 `SKILL.md` —— 里面写了完整的安装判断与调用约定，AI 可以照着做。也可以直接用附带的 `scripts/selftest.py` 由 AI 调用验证：

```powershell
.venv\Scripts\python.exe scripts\selftest.py
```

---

## 3. 工具清单（34 个）

| 阶段 | 工具 | 说明 |
|---|---|---|
| 连接 | `sw_status` | 查看连接/进程/文档/体积状态，任何异常先调它 |
| | `sw_launch` / `sw_kill` | 启动 / 强杀 SolidWorks |
| | `sw_lock` | 实例锁，多客户端并发时防冲突 |
| | `sw_show_window` | 把 SW 窗口前置 |
| 文档 | `sw_new_part` / `sw_open` / `sw_list_docs` / `sw_close` | 零件生命周期 |
| 草图 | `sw_sketch` | 在基准面或实体面上画 `rect` / `circle` / `line` / `polyline` / `arc` / `centerline` |
| 基准 | `sw_plane` | 创建偏移基准面，随后 `sw_sketch(plane=返回名)` 直接用 |
| 实体 | `sw_extrude` | 拉伸凸台 |
| | `sw_revolve` | 旋转凸台（回转体：轴/盘/法兰），自带绕错轴防呆校验 |
| | `sw_cut` | 拉伸切除（返回实测切深） |
| | `sw_hole` / `sw_hole_linear` / `sw_hole_circle` | 单孔 / 排孔 / 圆周孔 |
| 螺纹 | `sw_helix` / `sw_sweep_cut` | 螺旋线 + 扫掠切除（做螺纹） |
| 查询 | `sw_edges` / `sw_faces` | 枚举边/面，选边选面前先查 |
| | `sw_measure` | 测量验收（体积/质量/包围盒） |
| | `sw_materials` | 查询本机材质库 |
| 细节 | `sw_chamfer` / `sw_fillet` / `sw_mirror` | 倒角 / 圆角 / 镜像 |
| | `sw_pattern_linear` / `sw_pattern_circular` | 线性阵列 / 圆周阵列 |
| 输出 | `sw_save` | 保存零件（可带材料名） |
| | `sw_drawing` | 出工程图（三视图 + 轴测） |
| | `sw_export` | 导出 STEP / IGES / STL / PDF / DXF |
| | `sw_screenshot` | 截图（`view=iso/front/top/right/back`，`clean=true` 隐藏基准面） |
| 维护 | `sw_cleanup` | 大扫除：删失败操作留下的孤儿草图、隐藏自建基准面（`dry_run=true` 预览） |
| 逃生舱 | `sw_run_script` | 跑任意 Python 脚本，可直接 `import swapi` 调底层 API |

每个建模类工具的回执都带体积对账字段：`added_mm3` / `removed_mm3` / `cut_depth_measured_mm` / `volume_mm3` / `features`。**看回执里的数字，不要只看 `ok`。**

---

## 4. 快速验证

装好后对 AI 说：

> 用 solidworks-cad 新建一个 40×30×20 的方块，打一个 Ø8 通孔，倒 C2 角，保存并截图给我看。

预期：AI 调 `sw_launch` → `sw_new_part` → `sw_sketch` → `sw_extrude`（回执 `added_mm3=24000`）→ 打孔 → 倒角 → `sw_save` → `sw_screenshot`，最后给你一张图。体积应该是 24000 − π×4²×20 ≈ 22,994 mm³（再减去倒角量）。

---

## 5. 使用约定（写给你的 AI 看，也是踩坑总结）

这个封装跑在真实 SolidWorks 上，有几处**必须遵守的语义**，否则会出现"回执说成功、几何其实跑偏"的情况：

1. **`sw_cut(depth=d)` 的实测深度可能不等于 d。** 原因在底层 COM 的 `FeatureCut3` 方向语义。回执里的 `cut_depth_measured_mm` 和 `warnings` 就是用来抓这个的——`ratio` 不是 1.0 时不要相信"切完了"，先量。
2. **实体面草图的坐标是世界坐标，不是相对点击点。** 用 `face_point` 时，圆/矩形的 `cx/cy` 要按零件绝对坐标给；回执里的 `sketch_frame.origin_mm/normal` 是草图真正落点，跟你要的面不一致时会带警告。
3. **多轮廓一次切除不稳定。** 多个孔/槽请拆成逐个单独切除，或改用"加料"（长出针/凸台）表达。
4. **`sw_save` 只信任 `sw_status` 读回的材料名**，不要相信传入值回显。
5. 报错时先 `sw_status`，再看 `hint` / `next` 字段，里面有可执行建议。
6. **回转体轮廓不能横跨旋转轴**（轴穿过剖面 = 非法，API 静默拒绝）。
   画圆管时让剖面完全落在轴的一侧（如径向 y∈[10,30]、轴向 x∈[±5]）。
7. `arc` 与 polyline 拼轮廓时不用手动闭合——只要折线两端搭在圆弧端点
   上，服务端会自动抑制 polyline 的补线，避免画出重合弦线。

完整建模规范见 [`docs/solidworks-modeling.md`](docs/solidworks-modeling.md)（17k 字，含各特征的参数语义、坐标系约定、失败诊断表）。

---

## 6. 目录结构

```
solidworks-cad-mcp/
├── mcp/
│   └── sw_mcp_server.py     MCP 协议层：JSON-RPC、工具 schema、体积对账、实例锁
├── tools/
│   ├── swapi.py             SolidWorks COM 驱动核心（18k 行，几何/草图/特征/导出）
│   ├── sw_bridge.py         桥接层：文档生命周期、脚本执行沙箱、导入导出
│   ├── conn_state.py        会话状态持久化
│   ├── physics_bridge.py    材料/载荷/校核子模块
│   └── physics/             国标材料库、FEA 求解、几何门禁
├── docs/
│   └── solidworks-modeling.md   建模规范与 API 语义手册
├── scripts/
│   └── selftest.py          装完自检：起服务端 → 建零件 → 拉伸 → 截图
├── install.ps1              Windows 一键安装
├── mcp.json.example         配置模板
└── requirements.txt
```

---

## 7. 常见问题

**Q：`sw_status` 返回 `connected:false`**
A：本机没开 SolidWorks。调 `sw_launch`，冷启动要 60~120 秒，别急着判失败。

**Q：报 `另一个 MCP 进程已持有 SW 锁，本进程只读`**
A：说明本机已有另一个 MCP 服务端在跑（同一台机器只允许一个进程驱动 SolidWorks，否则两个服务端会互相把模型搞乱）。这个进程只能读，不能建模。处理方式：

```text
sw_lock{action:"status"}                      # 看 server_processes 里是哪个 pid
sw_lock{action:"takeover", force_pid:<pid>}   # 确认那个没在建模，接管/结束它
```

同机确实要跑两份互不干扰的实例（调试、自检），给新实例设不同的互斥体名：

```json
"env": { "SW_MUTEX_NAME": "Local\\SolidWorksCADMCP_Second" }
```

**Q：`import win32com` 失败 / `Class not registered`**
A：Python 位数和 SolidWorks 不一致（32 位 Python 连不上 64 位 SW），或 pywin32 没装到当前解释器。用 `install.ps1` 建的 `.venv` 就不会有这个问题。

**Q：建模时电脑连响提示音**
A：底层 SolidWorks 每次内部报错都会触发一声系统蜂鸣。通常是多轮廓切除被拒后在重试。让 AI 拆成单轮廓，或改加料方向。

**Q：能建装配体吗？**
A：当前版本聚焦单零件建模（`sw_*` 全部作用于活动零件）。装配体通过 `sw_run_script` 调 `swapi` 的底层接口可以做，但没有封装成工具。

---

## 8. 许可

MIT，见 [LICENSE](LICENSE)。

`tools/` 下的 `swapi.py` / `sw_bridge.py` 是 SolidWorks COM 驱动层，本仓库只做发布整理与路径适配，几何实现未改动。
