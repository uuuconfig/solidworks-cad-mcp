---
name: solidworks-cad
description: 在本机 SolidWorks 里直接建模、出图、导出。当用户说「画一个 X」「做个零件」「改一下尺寸」「出个工程图/PDF/DXF」「用 SolidWorks 建模」时使用。工具名形如 mcp__solidworks-cad__sw_*，单位统一 mm。
---

# SolidWorks CAD MCP — 安装与使用手册（给 AI 读）

这个仓库是一个 **MCP 服务端**，把 SolidWorks 的 COM 接口暴露成 31 个工具。你的任务是：**在这台设备上把它装起来并连上，然后直接开始建模。**

先做环境判定，再动手。

## 第 0 步：环境判定（必须做，别跳）

| 检查 | 命令（Windows） | 不合格如何处理 |
|---|---|---|
| 操作系统 | `$PSVersionTable.OS` 或 `[Environment]::OSVersion` | 非 Windows → 直接告诉用户：COM 依赖 Windows，此仓库在当前设备无法运行 |
| SolidWorks | `Get-ChildItem "C:\Program Files\SOLIDWORKS Corp" -Recurse -Filter SLDWORKS.exe -ErrorAction SilentlyContinue` | 找不到 → 让用户确认安装路径；装了但没激活 → 提示必须先激活 |
| Python | `py -3 -c "import struct;print(struct.calcsize('P')*8, __import__('sys').version)"` | 必须是 **64 位**（输出 `64`）；没有 Python → 先装 64 位 Python 3.10+ |

Python 位数必须和 SolidWorks 一致，32 位 Python 连不上 64 位 SolidWorks（会报 `Class not registered`）。

## 第 1 步：装

```powershell
git clone https://github.com/uuuconfig/solidworks-cad-mcp.git
cd solidworks-cad-mcp
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.ps1` 做四件事：建 `.venv` → 装 `pywin32` → 探测 `SLDWORKS.exe` → 把 MCP 配置**合并**写进客户端配置（已自动备份原文件）。

它会打印 selftest 结果。看到 `tools: 34` 就算装好了。

如果用户要求手动控制，就跳过脚本、自己做等价操作：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install pywin32
```

然后往客户端配置里合并这一段（路径改成实际绝对路径，**反斜杠要双写**）：

```json
{
  "mcpServers": {
    "solidworks-cad": {
      "command": "<仓库>\\.venv\\Scripts\\python.exe",
      "args": ["<仓库>\\mcp\\sw_mcp_server.py"],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "SW_STATE_DIR": "<仓库>\\.state",
        "SW_OUT_DIR": "<仓库>\\output"
      }
    }
  }
}
```

配置位置：WorkBuddy `~/.workbuddy/mcp.json`；Claude Desktop `%APPDATA%\Claude\claude_desktop_config.json`；Cursor `~/.cursor/mcp.json`。

**改完必须重启客户端**，MCP 只在启动时读配置。装好后本会话内可能还看不到 `mcp__solidworks-cad__*` 工具，要提示用户重启。

## 第 2 步：验证

```
sw_status{}                     # 应先看到 connected:false、tools_dir 指向仓库 tools/
sw_launch{}                     # 冷启动 60~120 秒，正常。不要因为慢就判失败
sw_status{}                     # connected:true
```

完全不想碰 SolidWorks 界面时，也可以直接跑仓库自带的自检：

```powershell
.\.venv\Scripts\python.exe scripts\selftest.py          # 只测协议与工具清单
.\.venv\Scripts\python.exe scripts\selftest.py --model  # 真建一个方块（会开 SW）
```

## 第 3 步：建模（调用约定）

单位**统一 mm**。标准流程：

```
sw_new_part{material?}          → 新零件（不传材质会自动挑碳钢）
sw_sketch{plane, shapes[]}      → 画草图（rect/circle/line/polyline/arc/centerline）
sw_extrude{depth}               → 拉伸
sw_revolve{angle_deg?}          → 旋转成体（回转体：草图需含 centerline 旋转轴）
sw_plane{base_plane, offset_mm} → 建偏移基准面，之后 sw_sketch{plane:返回名}
sw_sketch{face_point, shapes[]} → 在实体面上画
sw_cut{depth} / sw_hole{...}    → 减料
sw_fillet / sw_chamfer / sw_pattern_*  → 细节
sw_cleanup{dry_run?}            → 清理失败操作留下的孤儿草图
sw_save{path, material?}        → 保存
sw_screenshot{view, clean} / sw_drawing / sw_export{format}  → 出图
```

回转体的坑：**轮廓不能横跨旋转轴**（轴穿过剖面 = 非法，API 静默返回失败）。
画圆管时剖面完全放在轴的一侧，例如绕 X 轴的圆管：`polyline[[-5,10],[5,10],[5,30],[-5,30]]`
+ `centerline[0,0,1,0]`。

### 五个必须遵守的语义（踩过的坑，违反就会静默出错）

1. **看数字，不看 `ok`。** 每个建模工具的回执都带 `added_mm3` / `removed_mm3` / `volume_mm3` / `features`。跟手算的理论值对一下，差得多就是几何跑偏了。
2. **`sw_cut(depth=d)` 的实测深度可能不等于 d。** 回执里 `cut_depth_measured_mm` 与 `cut_depth_ratio` 是真相；`ratio` 明显偏离 1 时，`warnings` 会说明，这时要么改走"加料"表达，要么分段验证。
3. **实体面草图的 `cx/cy` 是零件世界坐标，不是相对点击点。** 用 `face_point` 后，务必检查回执 `sketch_frame.origin_mm` 和 `normal` 是否等于你要的那个面；不一致时会有警告，别继续切。
4. **多轮廓一次切除不稳定。** 多个孔/槽拆成逐个单轮廓切；或者反过来用加料（长出针、凸台）表达。
5. **报错先 `sw_status`。** 回执里的 `hint` / `next` 字段是可直接执行的下一步建议。

### 出问题时的判断顺序

```
sw_status → 看 connected / lock_held / doc / features / volume
   未连接        → sw_launch（等 60~120s）
   lock_held     → 有别的会话占着，只读。让用户关掉重复客户端
   doc = null    → sw_new_part 或 sw_open
   体积不动      → 草图没闭合，或草图平面不在实体上 → sw_faces 查面
```

### 逃生舱

工具覆盖不到的特征，用 `sw_run_script` 跑 Python，脚本里可以 `import swapi` 直接调底层（18000 行的 SolidWorks COM 封装）。底层 API 语义查 `docs/solidworks-modeling.md`。

## 交付习惯

模型做完要给用户**能看的东西**：`sw_screenshot` 出等轴测 + 主视图，`sw_export` 出 STEP；出工程图用 `sw_drawing`。所有产物都落在 `SW_OUT_DIR`（默认 `<仓库>/output`），把绝对路径告诉用户。

## 报给用户的话术要点

- 装成功：说清楚装了到哪、配置改了哪个文件、需要重启客户端
- 装失败：说清楚卡在哪一步（Python 位数 / pywin32 / SolidWorks 路径 / 权限），别只说"失败了"
- 建模中：进度一句一句给，体积对账数字直接贴出来
