#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""sw_mcp_server.py — SolidWorks MCP 服务端

═══════════════════════════════════════════════════════════════════════════
这是什么
───────────────────────────────────────────────────────────────────────────
把 SolidWorks 的 COM 能力（tools/swapi.py，18000+ 行的封装）以 MCP 工具的
形式暴露给 AI 客户端。不依赖任何宿主框架、插件或后台服务，只保留
"建模 → 出图 → 导出"这条能真正产出工图的链路。

分层
───────────────────────────────────────────────────────────────────────────
· 直接 import 同一份 swapi.py / sw_bridge.py，几何代码【零改动】；
· 不经过 sw_bridge 的 main()，因此不需要外部监视器、不需要房间许可、
  不需要宿主签名 —— 那些是"多房间并行 + 防子代理作弊"的机制，
  单机单件建模场景下只是阻力；
· 会话状态全部落在本进程 + SW_STATE_DIR，可跨客户端会话重建。

进程模型
───────────────────────────────────────────────────────────────────────────
一个常驻 Python 进程 = MCP server = COM 客户端 = swapi 的持有者。
之所以常驻：每次工具调用都新起进程去 Dispatch 一次，冷启动要 60~120 秒，
不可用。因此 COM 连接在第一次真正需要时建立，之后一直复用。

【重要】stdout 是 MCP 协议通道，任何 print 都会污染协议流。
  swapi 内部有若干 print(u"[swapi][WARN] ...")，
  所以本文件在 import 任何项目模块【之前】就把 sys.stdout 重定向到 stderr，
  协议写回走保存下来的 _REAL_STDOUT。
═══════════════════════════════════════════════════════════════════════════

环境变量（都有默认值，一般不用设）:
  SW_TOOLS_DIR      swapi.py 所在目录，默认自动探测 <父目录>/tools 或 <本文件目录>/tools
  SW_STATE_DIR      运行状态目录，默认 <含 tools/ 的目录>/.state
  SW_OUT_DIR        默认输出目录，默认 <含 tools/ 的目录>/output
  SW_EXE            SLDWORKS.exe 路径，默认自动探测
  SW_DEFAULT_MATERIAL  默认材质名，默认自动从本机材质库挑一个碳钢
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import sys
import time
import traceback

# ══ ① 协议通道保护：必须在 import 项目模块之前完成 ══════════════════════════
_REAL_STDOUT = sys.stdout
sys.stdout = sys.stderr

# ══ ② 路径与运行环境 ═══════════════════════════════════════════════════════
_HERE = os.path.dirname(os.path.abspath(__file__))
_ENGINEERING = os.path.dirname(_HERE)                      # ...\engineering 或仓库根


def _pick_tools_dir():
    """定位 tools/（swapi.py 所在目录）。

    兼容两种布局，按顺序取第一个真实存在的：
      ① <parent>/tools   —— 原始工程 engineering/mcp/ + engineering/tools/
      ② <here>/tools     —— 本仓库扁平布局 mcp/ + tools/（发布版就是这种）
    都不存在时退回 ①，让后续 import 报出可读的路径错误。
    """
    for c in (os.path.join(_ENGINEERING, "tools"), os.path.join(_HERE, "tools")):
        if os.path.isdir(c):
            return os.path.abspath(c)
    return os.path.abspath(os.path.join(_ENGINEERING, "tools"))


_DEFAULT_TOOLS = _pick_tools_dir()
_ROOT = os.path.dirname(_DEFAULT_TOOLS)                     # 含 tools/ 的那一层 = 运行根

TOOLS_DIR = os.path.abspath(os.environ.get("SW_TOOLS_DIR") or _DEFAULT_TOOLS)
STATE_DIR = os.path.abspath(os.environ.get("SW_STATE_DIR") or os.path.join(_ROOT, ".state"))
OUT_DIR = os.path.abspath(os.environ.get("SW_OUT_DIR") or os.path.join(_ROOT, "output"))

for _d in (STATE_DIR, OUT_DIR):
    os.makedirs(_d, exist_ok=True)

# swapi / sw_bridge 通过这两个变量定位根目录与状态目录（与驱动层同一套约定）
os.environ.setdefault("SWMCP_ENGINEERING_ROOT", _ENGINEERING)
os.environ.setdefault("SWMCP_STATE_DIR", STATE_DIR)
# 中文输出在 Windows 上必须显式 UTF-8，否则管道里会 UnicodeEncodeError
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

SERVER_NAME = "solidworks-cad"
SERVER_VERSION = "1.1.0"
PROTOCOL_VERSION = "2024-11-05"

_EXE_HINT = os.environ.get("SW_EXE") or r"D:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe"


# ══ ③ 基础工具函数 ═════════════════════════════════════════════════════════
def _log(msg: str) -> None:
    try:
        sys.stderr.write("[sw-mcp] %s\n" % msg)
        sys.stderr.flush()
    except Exception:
        pass


def _send(obj: dict) -> None:
    """写一条 JSON-RPC 消息到真正的 stdout。"""
    try:
        _REAL_STDOUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
        _REAL_STDOUT.flush()
    except Exception as e:  # 协议通道挂了就只能记日志
        _log("send failed: %r" % (e,))


def _ok(payload) -> dict:
    text = payload if isinstance(payload, str) else json.dumps(
        payload, ensure_ascii=False, indent=2, default=_json_safe)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _json_safe(o):
    """把 COM 对象/方法转成可序列化的描述。

    sw_bridge 的部分返回里夹着裸 COM 方法（如实测 sw_open 返回的
    dict 里就有），直接 json.dumps 会抛 "Object of type method is
    not JSON serializable"，把一个成功的操作变成 TOOL_FAILED。
    """
    try:
        return "<%s>" % type(o).__name__
    except Exception:
        return "<unserializable>"


def _err(code: str, message: str, hint: str = "") -> dict:
    """裸错误返回。工具调用已统一走 SolidWorksServer._fail（额外附 state），
    这里保留给外部脚本/一次性测试用，不要在新代码里直接用。"""
    body = {"ok": False, "code": code, "error": message}
    if hint:
        body["hint"] = hint
    return {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False, indent=2)}],
            "isError": True}


# ══ ③.5 调用体验层 ═════════════════════════════════════════════════════════
# 目标：调用方（人和 LLM）只看返回就能知道「刚才发生了什么、现在模型是什么
# 状态、下一步该调哪个工具、报错该怎么修」，不需要读 traceback、不需要反复
# 调 sw_status 探路。这一层不新增任何工具，只改交互质量。

# 工具中文短名：用于返回摘要与 MCP annotations.title
_TITLES = {
    "sw_status": "查看状态", "sw_launch": "启动 SW", "sw_kill": "强杀 SW",
    "sw_new_part": "新建零件", "sw_sketch": "画草图", "sw_extrude": "拉伸",
    "sw_plane": "建偏移面", "sw_revolve": "旋转成体",
    "sw_cut": "切除", "sw_hole": "打孔", "sw_save": "保存",
    "sw_drawing": "出工程图", "sw_export": "导出", "sw_show_window": "前置窗口",
    "sw_screenshot": "截图", "sw_open": "打开文档", "sw_list_docs": "列出文档",
    "sw_close": "关闭文档", "sw_materials": "查材质", "sw_helix": "螺旋线",
    "sw_sweep_cut": "扫掠切除", "sw_measure": "测量验收", "sw_edges": "列边",
    "sw_faces": "列面", "sw_chamfer": "倒角", "sw_fillet": "圆角",
    "sw_mirror": "镜像", "sw_pattern_linear": "线性阵列",
    "sw_pattern_circular": "圆阵列", "sw_hole_circle": "圆周孔",
    "sw_hole_linear": "排孔", "sw_lock": "实例锁", "sw_run_script": "跑脚本",
    "sw_cleanup": "大扫除",
}

# 只读工具：客户端可据此提示"这个调用不改模型"
_READONLY = frozenset((
    "sw_status", "sw_list_docs", "sw_materials", "sw_measure",
    "sw_edges", "sw_faces", "sw_lock",
))
# 会丢东西/关窗口的工具：客户端可据此加危险色
_DESTRUCTIVE = frozenset(("sw_kill", "sw_close", "sw_new_part"))

# tools/list 的展示顺序 = 标准建模流程顺序
_GROUP_ORDER = (
    # ① 连接与环境
    "sw_status", "sw_launch", "sw_kill", "sw_lock", "sw_show_window",
    # ② 文档
    "sw_new_part", "sw_open", "sw_list_docs", "sw_close",
    # ③ 草图 → 实体
    "sw_sketch", "sw_plane", "sw_extrude", "sw_revolve", "sw_cut", "sw_hole",
    "sw_hole_circle", "sw_hole_linear",
    # ④ 螺纹 / 扫掠
    "sw_helix", "sw_sweep_cut",
    # ⑤ 查询（选边选面前先查）
    "sw_edges", "sw_faces", "sw_measure", "sw_materials",
    # ⑥ 细节特征
    "sw_chamfer", "sw_fillet", "sw_mirror",
    "sw_pattern_linear", "sw_pattern_circular",
    # ⑦ 输出与逃生舱
    "sw_save", "sw_drawing", "sw_export", "sw_screenshot",
    "sw_cleanup", "sw_run_script",
)

_TYPE_ALIASES = {
    "number": (int, float), "integer": (int,), "string": (str,),
    "boolean": (bool,), "array": (list, tuple), "object": (dict,),
}
# 这些参数名天然是「列表」，传单个值时自动包成列表（实测最常见的误用）
_LISTISH = frozenset(("shapes", "edges", "features", "path_types", "args",
                      "faces", "points", "profile"))

_TRUE_STR = frozenset(("true", "1", "yes", "y", "on", "是"))
_FALSE_STR = frozenset(("false", "0", "no", "n", "off", "否", ""))


def _coerce_args(schema, args):
    """把"几乎对"的参数修正成"对"，并记下改了什么。

    为什么不是直接报错：调用方（LLM）传 "10" 而不是 10、传 edges=3 而不是
    [3]，是极高频的低级摩擦。每次弹回重来一轮，成本远超容错转换。
    转换必须【告知】（notes 会回显到返回的 warnings 里），不能静默 ——
    否则"我传了 30 结果做了 3"这种事故查不出来。
    """
    props = (schema or {}).get("properties") or {}
    notes = []
    out = {}
    for k, v in (args or {}).items():
        spec = props.get(k) or {}
        t = spec.get("type")
        if v is None:
            out[k] = v
            continue

        # 单值 → 列表
        if t == "array" and not isinstance(v, (list, tuple)):
            if isinstance(v, dict):
                out[k] = [v]
            else:
                out[k] = [v]
            notes.append("参数 %s 收到单值 %r，已按列表 [%r] 处理" % (k, v, v))
            continue
        if t is None and k in _LISTISH and not isinstance(v, (list, tuple, dict)):
            out[k] = [v]
            notes.append("参数 %s 收到单值 %r，已按列表处理" % (k, v))
            continue

        # 字符串数字 → 数字
        if t in ("number", "integer") and isinstance(v, str):
            s = v.strip()
            try:
                f = float(s)
                if t == "integer" and f != int(f):
                    raise ValueError
                out[k] = int(f) if t == "integer" else f
                notes.append("参数 %s 收到字符串 %r，已转为数字 %s" % (k, s, out[k]))
            except ValueError:
                out[k] = v           # 转不了就原样留着，交给校验器报错
            continue

        # 字符串布尔 → 布尔
        if t == "boolean" and isinstance(v, str):
            if v.strip().lower() in _TRUE_STR:
                out[k] = True
                notes.append("参数 %s 收到字符串 %r，已转为 true" % (k, v))
            elif v.strip().lower() in _FALSE_STR:
                out[k] = False
                notes.append("参数 %s 收到字符串 %r，已转为 false" % (k, v))
            else:
                out[k] = v
            continue

        # 字符串字段收到数字
        if t == "string" and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = str(v)
            notes.append("参数 %s 收到数字 %r，已转为字符串" % (k, v))
            continue

        out[k] = v
    return out, notes


def _check_args(schema, args):
    """返回 [(level, field, msg)]。level=error 会拦下调用，warning 只提示。"""
    props = (schema or {}).get("properties") or {}
    problems = []
    for k in ((schema or {}).get("required") or []):
        if args.get(k) is None:
            problems.append(("error", k, "缺少必填参数 %s（%s）"
                             % (k, (props.get(k) or {}).get("description", ""))))
    for k, v in (args or {}).items():
        if k not in props:
            near = difflib.get_close_matches(k, list(props), n=1, cutoff=0.55)
            problems.append(("warning", k, "未知参数 %s%s（本工具不读这个字段）"
                             % (k, ("，是否想用 %s？" % near[0]) if near else "")))
            continue
        spec = props.get(k) or {}
        t = spec.get("type")
        if v is None or t is None:
            continue
        want = _TYPE_ALIASES.get(t)
        if not want:
            continue
        # bool 是 int 的子类：既不能让它冒充 number，也不能让 1 冒充 True
        if t in ("number", "integer"):
            ok = isinstance(v, want) and not isinstance(v, bool)
        else:
            ok = isinstance(v, want)
        if not ok:
            problems.append(("error", k, "参数 %s 应为 %s，实际是 %s(%r)"
                             % (k, t, type(v).__name__, v)))
            continue
        if t in ("number", "integer"):
            for bound, op, bad in (("minimum", "<", lambda a, b: a < b),
                                   ("maximum", ">", lambda a, b: a > b)):
                lim = spec.get(bound)
                if lim is not None and bad(v, lim):
                    problems.append(("error", k, "参数 %s 应 %s %s，实际 %s"
                                     % (k, ">=" if op == "<" else "<=", lim, v)))
    return problems


# 报错关键字 → (错误码, 可执行的下一步)。按顺序匹配，先具体后笼统。
_ERR_RULES = (
    (("没有活动零件", "没有活动模型", "当前没有活动"),
     "NO_MODEL", "先 sw_new_part 新建零件，或 sw_open 打开已有零件"),
    (("当前零件没有实体", "没有实体"),
     "NO_BODY", "还没有实体可操作：先 sw_extrude 把草图拉成实体"),
    (("草图", "未结束"),
     "SKETCH_OPEN", "当前有草图没退出：先调 sw_extrude / sw_cut（会自动结束草图），"
                    "或 sw_sketch(end=true)"),
    (("选不中", "选择集为空", "未选中", "选择为空", "select"),
     "SELECT_EMPTY", "用 sw_edges / sw_faces 先查出真实索引再选，不要按坐标猜"),
    (("特征数未增加", "未真正去料", "体积没有减小", "体积反而减小"),
     "GEOMETRY_NOOP", "几何没有真正生成，该步已回滚；检查尺寸方向/草图是否闭合，"
                      "必要时 sw_measure 看当前体积"),
    (("找不到文件", "文件不存在", "no such file"),
     "FILE_NOT_FOUND", "确认路径存在（先 sw_list_docs 或看返回的 out_dir）"),
    (("PermissionError", "另一个程序正在使用", "拒绝访问"),
     "FILE_LOCKED", "文件被占用：关掉打开它的 SW 窗口/资源管理器预览后重试"),
    (("找不到成员", "-2147352573"),
     "COM_UNSUPPORTED", "该 COM 接口在本机 SW 版本不可用，换等价路径"
                        "（例：螺纹用 sw_helix + sw_sweep_cut，不要用原生螺纹特征）"),
    (("超时", "timeout", "timed out"),
     "TIMEOUT", "操作超时：先 sw_status 看 SW 是否卡死（白窗口），"
                "必要时 sw_kill 后重来"),
    (("无法转换", "could not convert", "invalid literal", "expected float"),
     "BAD_ARGS", "参数类型不对，按工具 schema 传数字（不要带单位字符串，如 \"3mm\"）"),
)


def _diagnose(exc):
    """异常 → {code, hint, retryable, rolled_back}。人话优先，traceback 只进日志。"""
    msg = str(exc or "").strip() or type(exc).__name__
    low = msg.lower()
    code, hint = "TOOL_FAILED", ""
    if isinstance(exc, ToolBusy):
        return {"code": "SW_BUSY",
                "hint": "调 sw_lock(action='status') 查 owner_pid；"
                        "该进程已不在建模就 sw_lock(action='takeover')",
                "retryable": True, "rolled_back": False}
    for keys, c, h in _ERR_RULES:
        if any(k.lower() in low for k in keys):
            code, hint = c, h
            break
    else:
        if isinstance(exc, (ValueError, TypeError, KeyError)):
            code, hint = "BAD_ARGS", "检查参数名与类型；本工具的 schema 见 tools/list"
    # _FeatureTxn 会在消息里明确写"已自动撤销该步"
    rolled = ("已自动撤销" in msg) or ("自动撤销失败" in msg)
    retry = code in ("SW_BUSY", "TIMEOUT", "FILE_LOCKED", "SELECT_EMPTY", "SKETCH_OPEN")
    if rolled:
        hint = (hint + "；" if hint else "") + "该步已自动回滚，模型停在操作前的状态"
    return {"code": code, "hint": hint, "retryable": retry, "rolled_back": rolled}


def _fmt_num(v, nd=3):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return ("%." + str(nd) + "f") % f


class ToolBusy(RuntimeError):
    """SW 实例锁被占用。

    单独一个类型是为了让 call_tool 能把它映射成 SW_BUSY，
    而不是和真正的建模异常一起混成 TOOL_FAILED —— 调用方对这两种
    错误的处理方式完全不同（前者等/接管，后者改参数）。
    """


class _FeatureTxn:
    """特征事务：进入时快照特征数与体积，退出时校验，失败自动撤销。

    【为什么要它】SolidWorks 大量 API 在失败时【返回 None 而不抛异常】
    （实测 InsertCutSwept4 / InsertRefPlane / CreateFeature(87) 全是这样）。
    只靠 try/except 会把"什么都没做"当成成功，然后错误在下面十几个特征
    之后才以"某个边选不中"的形式爆出来，极难回溯。

    这里用两个硬指标判定：
      · 特征数必须增加（create / remove / add 三种期望都要求）
      · 切除必须使体积变小，增料必须使体积变大
    不满足就 EditUndo2 回滚，不留半成品。
    """

    def __init__(self, srv, label, expect="create"):
        self.srv = srv
        self.label = label
        self.expect = expect            # create / remove / add
        self.model = None
        self.before = []
        self.new = []          # 展示用：已剔除材质/基准面/草图等树节点
        self.new_all = []      # 判定用：全量新增节点
        self.v0 = None
        self.v1 = None
        self.dv = None
        self.blank_part = False

    def __enter__(self):
        self.model = self.srv._ensure_model()
        self.before = self.srv._feat_names(self.model)
        self.v0 = self.srv._vol(self.model)
        # 【新增 2026-11-28】空零件读不到体积（无实体 -> GetMassProperties 返回 None），
        # 于是"第一个特征"那条事务 dv 恒为 None、整条体积校验形同虚设
        # （实测：新零件第一次 extrude 时 added_mm3=None、判定只剩"特征数+1"）。
        # 这里在【确认为空零件】时把 v0 记作 0，让首件也能判方向。
        self.blank_part = False
        if self.v0 is None:
            try:
                self.blank_part = not bool(self.srv._model_features(self.model))
            except Exception:
                self.blank_part = False
            if self.blank_part:
                self.v0 = 0.0
        return self

    def __exit__(self, et, ev, tb):
        if et is not None:
            return False                # 已经抛异常了，交给上层
        after = self.srv._feat_names(self.model)
        # new_all 用于【判定】，new 用于【展示】。
        # 判定必须看全量：GetFeatures 会带出"普通碳钢"材质、基准面、文件夹等
        # 树节点，若拿它们当建模特征去 diff，一不小心就会把"只改了材质"当成
        # "新建了特征"。展示则相反，必须剔掉这些垃圾节点，否则 brief 会写成
        # "新增特征 普通碳钢、凸台-拉伸1"，看起来像材质也被拉伸了。
        self.new_all = [n for n in after if n not in self.before]
        self.new = self.new_all
        try:
            valid = set(self.srv._model_features(self.model))
            shown = [n for n in self.new_all if n in valid]
            if shown:
                self.new = shown
        except Exception:
            pass
        self.v1 = self.srv._vol(self.model)
        if self.v0 is not None and self.v1 is not None:
            self.dv = self.v0 - self.v1

        # ── 【P0 修复 2026-11-28】符号判反了 ──────────────────────────────
        # dv = 体积前 − 体积后：dv > 0 才是【去料】，dv < 0 是【增料】。
        # 原 add 分支写成 `self.dv < -1e-6 -> 失败`，而增料时 dv 恰好恒为负，
        # 于是【每一次成功的拉伸都被判失败】并触发回滚：
        #   实测凸台 ΔV=-1520.53、轴 -353.43、接线座 -1120、铭牌 -180，
        #   四个几何全部正确，回执却全红，调用方会误以为模型坏了而去重做。
        # 现改为按 -dv（增料量）判定，并补上 dv 读不到时的降级处理。
        bad = None
        if not self.new_all:
            bad = "特征数未增加（SolidWorks 返回 None 而未抛异常）"
        elif self.dv is None:
            # 体积读不到（个别版本偶发）→ 不据此判几何，仅视为无校验
            pass
        elif self.expect == "remove" and self.dv <= 1e-6:
            bad = ("切除后体积没有减小（ΔV=%s mm³），切除未真正去料"
                   % round(self.dv, 6))
        elif self.expect == "add" and (-self.dv) <= 1e-6:
            bad = ("增料后体积没有增加（ΔV=%s mm³），拉伸未真正生成"
                   % abs(round(self.dv, 6)))

        if bad:
            undone = self._undo()
            raise RuntimeError("%s 失败：%s。%s"
                               % (self.label, bad,
                                  "已自动撤销该步" if undone else "自动撤销失败，请检查模型"))
        return False

    def _undo(self):
        # EditUndo2 的返回值在不同 SW 版本上不稳定，不能拿它判定成败；
        # 用事实说话：特征数回到事务前就算撤销成功。
        try:
            self.model.EditUndo2(1)
        except Exception:
            try:
                self.model.ClearSelection2(True)
            except Exception:
                pass
            return False
        try:
            return len(self.srv._feat_names(self.model)) <= len(self.before)
        except Exception:
            return False


def _val(x, default=None):
    """late-binding 下 COM 属性可能是方法，也可能是值 —— 统一取值。"""
    try:
        return x() if callable(x) else x
    except Exception:
        return default


def _sketch_frame(m):
    """读当前活动草图的【真实】世界坐标系：原点 mm + 法向单位向量。

    【为什么需要 2026-11-28】sw_sketch 的 sketch_on 一直把入参原样回显，
    但 begin_sketch_on_face 会挑错面：实测请求顶面 (4,2,5)，草图实际落到
    y=+5 侧面（法向 -Y）；请求 (0,0,4)（实体内）时它按圆柱坐标解释并生成
    "圆柱侧面草图"。调用方看不到真相，后面 cut 全失败还以为是自己的问题。

    语义标定（2026-11-28 两个已知面反推确认）：
      · IMathTransform.ArrayData 为 16 个 double，[0..8] 为 3x3 旋转，
        [9..11] 为平移（米）；
      · 原点 = -Rᵀ·t（R 按行取 arr[0:3]/[3:6]/[6:9]），法向 = R 的第 3 列。
    契约：永不抛异常；读不到返回 None 或 {"error": ...}。
    """
    try:
        sk = None
        try:
            sk = m.skm.ActiveSketch
        except Exception:
            sk = None
        if sk is None:
            return None
        mt = getattr(sk, "ModelToSketchTransform", None)
        if mt is None:
            return {"error": "ActiveSketch.ModelToSketchTransform 不可用"}
        arr = [float(v) for v in mt.ArrayData]
        if len(arr) < 12:
            return {"error": "ArrayData 长度不足: %d" % len(arr)}
        C = [[arr[0], arr[3], arr[6]],
             [arr[1], arr[4], arr[7]],
             [arr[2], arr[5], arr[8]]]
        t = arr[9:12]
        origin = [-sum(C[k][i] * t[k] for k in range(3)) for i in range(3)]
        normal = [C[r][2] for r in range(3)]
        try:
            name = str(sk.Name)
        except Exception:
            name = None
        return {"name": name,
                "origin_mm": [round(v * 1000.0, 3) for v in origin],
                "normal": [round(v, 3) for v in normal]}
    except Exception as e:
        return {"error": repr(e)}


def _plane_miss_mm(frame, point):
    """点 point 到 frame 所定义平面的距离（mm）；算不出返回 None。"""
    try:
        o = frame["origin_mm"]
        n = frame["normal"]
        d = sum((float(point[i]) - o[i]) * n[i] for i in range(3))
        return abs(d)
    except Exception:
        return None


def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_out(path: str, default_name: str, suffix: str) -> str:
    """把模型给的相对路径归到输出目录，并补后缀。"""
    p = (path or "").strip()
    if not p:
        p = os.path.join(OUT_DIR, default_name)
    elif not os.path.isabs(p):
        p = os.path.join(OUT_DIR, p)
    p = os.path.abspath(p)
    if suffix and not p.lower().endswith(suffix.lower()):
        p += suffix
    os.makedirs(os.path.dirname(p) or OUT_DIR, exist_ok=True)
    return p


def _file_info(path: str) -> dict:
    if not path or not os.path.isfile(path):
        return {"path": path, "exists": False}
    st = os.stat(path)
    return {"path": path, "exists": True, "size": st.st_size, "md5": _md5(path),
            "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))}


class _InstanceLock:
    """单实例锁：Windows 命名互斥体（内核对象），不再依赖锁文件。

    【为什么换掉文件锁】原实现用 msvcrt.locking 锁 sw_mcp.lock 的第 1 个
    字节。实测事故链：
      · 残留的 MCP 进程持有该文件后，新进程连 open() 都抛
        PermissionError(13)，od 报 "Device or resource busy"；
      · 文件内容为空 → 拿不到 owner PID，删不掉也改不了名；
      · 结果整个服务永久不可用，只能手工 taskkill 才恢复。
    这是与建模完全无关的故障模式。

    命名互斥体由内核管理：
      · 持有进程退出/崩溃时内核自动释放，不会留僵尸锁；
      · WaitForSingleObject 返回 WAIT_ABANDONED 明确表示"上一个持有者
        异常退出"，是可安全接管的信号；
      · 不再存在"文件被独占导致 open 失败"这条路径。

    owner 信息另写一个 JSON 状态文件，【仅作诊断】：写不进去不影响互斥，
    读不到就报 unknown。
    """

    # 互斥体名可通过 SW_MUTEX_NAME 覆盖：同一台机器要跑两份互不干扰的实例
    # （例如自检 / 并行调试）时用得上。默认仍是全局单实例，避免两个服务端
    # 同时驱动同一个 SolidWorks 把模型搞乱。
    MUTEX_NAME = (os.environ.get("SW_MUTEX_NAME")
                  or r"Local\WorkBuddy_SolidWorks_MCP_Instance")
    _WAIT_OBJECT_0 = 0x00000000
    _WAIT_ABANDONED = 0x00000080

    def __init__(self, path: str):
        self.path = path            # 诊断状态文件，不是锁本体
        self.handle = None
        self.held = False
        self.abandoned = False

    # ── 互斥体 ────────────────────────────────────────────────────────────
    def acquire(self) -> bool:
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            # 64 位下 HANDLE 是指针，必须显式声明，否则会被截成 32 位
            k32.CreateMutexW.restype = ctypes.c_void_p
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                         ctypes.c_wchar_p]
            k32.WaitForSingleObject.restype = ctypes.c_ulong
            k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            self._k32 = k32
            h = k32.CreateMutexW(None, 0, self.MUTEX_NAME)
            if not h:
                _log("CreateMutexW failed")
                return False
            r = k32.WaitForSingleObject(h, 0)
            if r in (self._WAIT_OBJECT_0, self._WAIT_ABANDONED):
                self.handle = h
                self.held = True
                self.abandoned = (r == self._WAIT_ABANDONED)
                if self.abandoned:
                    _log("mutex abandoned by crashed holder -> taken over")
                self._write_state()
                return True
            # 别人持有：只关掉自己这个句柄，不影响对方
            try:
                k32.CloseHandle(ctypes.c_void_p(h))
            except Exception:
                pass
            return False
        except Exception as e:
            _log("instance lock not acquired: %r" % (e,))
            return False

    def _write_state(self):
        """记录持有者信息供 sw_lock 诊断。写失败不影响互斥。"""
        try:
            data = {"pid": os.getpid(),
                    "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "exe": sys.executable,
                    "mutex": self.MUTEX_NAME,
                    "abandoned_takeover": bool(self.abandoned)}
            tmp = "%s.tmp%d" % (self.path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            try:
                os.replace(tmp, self.path)
            except Exception:
                _log("state replace skipped, kept %s" % tmp)
        except Exception as e:
            _log("state write skipped: %r" % (e,))

    def release(self):
        try:
            k32 = getattr(self, "_k32", None)
            if self.handle and k32:
                import ctypes
                k32.ReleaseMutex(ctypes.c_void_p(self.handle))
                k32.CloseHandle(ctypes.c_void_p(self.handle))
        except Exception:
            pass
        self.handle = None
        self.held = False

    # ── 【P0-2】锁可观测 + 可接管 ─────────────────────────────────────────
    # 旧实现把 PID 写进锁文件却【没有任何代码读它】，报错只说"被另一个会话
    # 占用"。实测后果：残留的 MCP 进程拿着锁、SW 进程已被宿主回收，整个
    # 服务不可用且无从判断是谁占的，只能绕过 MCP 改用系统 python 直接跑。
    def owner_pid(self):
        """状态文件里记录的持有者 PID（JSON 新格式，兼容旧的纯数字格式）。"""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return int(json.load(f).get("pid") or 0) or None
        except Exception:
            pass
        try:
            with open(self.path, "rb") as f:
                raw = f.read(64).decode("ascii", "replace").strip()
            line = raw.splitlines()[0].strip() if raw else ""
            return int(line) if line else None
        except Exception:
            return None

    @staticmethod
    def pid_alive(pid):
        """PID 是否仍存活；探测失败按"活着"处理，避免误抢别人正在用的锁。"""
        if not pid:
            return False
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, int(pid))     # QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            k32.CloseHandle(h)
            if not ok:
                return True
            return code.value == 259                          # STILL_ACTIVE
        except Exception:
            return True

    @staticmethod
    def pid_exe(pid):
        """持有者是什么程序，用于判断"该不该结束它"。"""
        if not pid:
            return None
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, int(pid))
            if not h:
                return None
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            ok = k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
            k32.CloseHandle(h)
            return buf.value if ok else None
        except Exception:
            return None

    def owner_info(self):
        pid = self.owner_pid()
        info = {"state_file": self.path, "mutex": self.MUTEX_NAME,
                "held_by_me": self.held, "took_over_abandoned": self.abandoned,
                "owner_pid": pid, "owner_alive": self.pid_alive(pid),
                "owner_exe": self.pid_exe(pid)}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                info["owner_started_at"] = json.load(f).get("started_at")
        except Exception:
            pass
        return info

    # ── 残留服务进程定位 ──────────────────────────────────────────────────
    @staticmethod
    def scan_servers():
        """列出所有在跑 sw_mcp_server.py 的进程（排除自己）。

        互斥体无法反查持有者 PID，这是唯一能定位"谁占着"的手段。
        文件锁时代拿不到 PID 就只能干瞪眼。
        """
        me = os.getpid()
        out = []
        try:
            import psutil
        except Exception as e:
            return [{"error": "psutil 不可用：%r" % (e,)}]
        for p in psutil.process_iter(["pid", "cmdline", "create_time"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
                if "sw_mcp_server" not in cmd:
                    continue
                if p.info["pid"] == me:
                    continue
                out.append({"pid": p.info["pid"],
                            "started": time.strftime(
                                "%Y-%m-%d %H:%M:%S",
                                time.localtime(p.info.get("create_time") or 0)),
                            "cmdline": cmd[:150]})
            except Exception:
                pass
        return out

    @staticmethod
    def kill_server_pid(pid):
        """结束一个【确认是本服务】的进程；命令行不含 sw_mcp_server 一律拒绝。"""
        try:
            import psutil
            if int(pid) == os.getpid():
                return {"ok": False, "reason": "拒绝结束当前进程自己"}
            p = psutil.Process(int(pid))
            cmd = " ".join(p.cmdline())
            if "sw_mcp_server" not in cmd:
                return {"ok": False,
                        "reason": "PID %s 不是本服务进程（cmdline 不匹配），拒绝结束" % pid}
            p.kill()
            return {"ok": True, "killed": int(pid)}
        except Exception as e:
            return {"ok": False, "reason": repr(e)}

    def try_takeover(self, force_pid=None):
        """接管。
        · 已持锁 → 直接返回
        · 给了 force_pid → 只杀"确认是本服务"的那个进程，然后重新抢
        · 没给 → 列出候选进程但不擅自杀（可能另一个会话正在用）
        """
        if self.held:
            return {"ok": True, "held_by_me": True, "reason": "本进程已持锁"}
        info = self.owner_info()
        info["server_processes"] = self.scan_servers()
        if force_pid is not None:
            info["kill"] = self.kill_server_pid(force_pid)
            if info["kill"].get("ok"):
                time.sleep(0.5)
                self.held = bool(self.acquire())
            info["ok"] = self.held
            info["held_by_me"] = self.held
            info["reason"] = None if self.held else "结束进程后仍未拿到互斥体"
            return info
        info["ok"] = False
        info["held_by_me"] = False
        info["reason"] = ("互斥体被另一个进程持有。server_processes 里是候选；"
                          "确认某个没在建模型后，用 force_pid 结束它并接管。"
                          if info["server_processes"] else
                          "互斥体被持有，但没扫到本服务进程（可能是别的程序占着同名互斥体）。")
        return info


# ══ ④ MCP 服务本体 ═════════════════════════════════════════════════════════
class SolidWorksServer:
    def __init__(self):
        self.swapi = None
        self.sw_bridge = None
        self.sw = None
        self.model = None
        self.sketch_open = False
        self.default_material = None
        self.lock = _InstanceLock(os.path.join(STATE_DIR, "sw_mcp.lock"))
        self.lock_ok = self.lock.acquire()
        if not self.lock_ok:
            _log("WARN 另一个 MCP 进程已持有 SW 锁，本进程只读")

    # ── 惰性 import：让 initialize 立即响应，不必等 1.8s 的模块解析 ────────
    def _mods(self):
        if self.swapi is None:
            import swapi as _swapi
            import sw_bridge as _swb
            self.swapi = _swapi
            self.sw_bridge = _swb
            _log("modules loaded from %s" % TOOLS_DIR)
        return self.swapi, self.sw_bridge

    def _require_lock(self):
        if not self.lock_ok:
            # 启动时抢锁失败并不代表现在还被占：占用者可能已经退出了。
            # 先自愈一次再报错，避免"必须重启会话"才能恢复。
            try:
                if self.lock.acquire():
                    self.lock_ok = True
                    _log("lock re-acquired (previous holder is gone)")
            except Exception as e:
                _log("lock retry failed: %r" % (e,))
        if not self.lock_ok:
            info = self.lock.owner_info()
            raise ToolBusy(
                "SW 实例互斥体被另一个进程持有"
                "（owner_pid=%s, alive=%s, exe=%s）。"
                "调 sw_lock(action='status') 看 server_processes 列表，"
                "再用 sw_lock(action='takeover', force_pid=<pid>) 接管。"
                % (info.get("owner_pid"), info.get("owner_alive"),
                   info.get("owner_exe")))

    # ── 连接策略 ──────────────────────────────────────────────────────────
    # 【实测 2026-11-27】用 Dispatch('SldWorks.Application') 冷启动 SW，
    #   窗口会停在「SOLIDWORKS Design」首页并整片留白（WebView2 首页初始化失败），
    #   模型其实建出来了（SaveBMP 能截到实体），但屏幕上什么都看不到。
    #   改用普通进程启动 SLDWORKS.exe，再用 GetActiveObject 附加 —— 界面完全正常。
    #   因此默认策略是：已在运行 → 附加；没在运行 → 普通启动 → 附加。
    def _sw_pids(self):
        try:
            _, swb = self._mods()
            return swb.cmd_sw_proc().get("pids") or []
        except Exception:
            return []

    def _spawn_sw(self, timeout_s=180):
        """以【普通进程】方式启动 SW（不经 COM），这是界面能正常渲染的关键。"""
        import subprocess
        swapi, _ = self._mods()
        exe = _EXE_HINT if os.path.isfile(_EXE_HINT) else None
        if not exe:
            try:
                exe = swapi.find_sldworks_exe()
            except Exception:
                exe = None
        if not exe or not os.path.isfile(exe):
            raise RuntimeError("找不到 SLDWORKS.exe。用环境变量 SW_EXE 指定完整路径。")
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        _log("spawning %s" % exe)
        # 先尝试"脱离作业对象"启动：否则宿主（WorkBuddy）一退出，
        # 作业会把 SW 一起杀掉，用户未保存的模型就没了。
        # 宿主作业若不允许 breakaway 会抛 OSError，退回普通 detached。
        for flags in (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB,
                      DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP):
            try:
                subprocess.Popen([exe], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True,
                                 creationflags=flags)
                _log("spawned with flags=0x%X" % flags)
                break
            except OSError as e:
                _log("spawn flags=0x%X failed: %r" % (flags, e))
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            if self._find_sw_window():
                _log("SW window up after %.1fs" % (time.time() - t0))
                return True
            time.sleep(2)
        raise RuntimeError("等待 SW 窗口超时（%ds）。可能被许可/登录对话框挡住，请手动点掉后重试。" % timeout_s)

    @staticmethod
    def _find_sw_window():
        try:
            import ctypes
            u32 = ctypes.windll.user32
            found = []
            EP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def cb(h, _l):
                if u32.IsWindowVisible(h):
                    n = u32.GetWindowTextLengthW(h)
                    if n:
                        b = ctypes.create_unicode_buffer(n + 1)
                        u32.GetWindowTextW(h, b, n + 1)
                        if "solidworks" in b.value.lower():
                            found.append(b.value)
                return True

            u32.EnumWindows(EP(cb), 0)
            return found[0] if found else None
        except Exception:
            return None

    def _attach(self):
        """GetActiveObject 附加到已在运行的 SW（本机实测可用，SW2026）。"""
        import win32com.client as wc
        app = wc.GetActiveObject("SldWorks.Application")
        if app is None:
            raise RuntimeError("GetActiveObject 返回 None")
        return app

    def _connect(self, mode=None):
        """建立或复用 COM 连接。mode: auto(默认) / attach / launch。"""
        swapi, _ = self._mods()
        if self.sw is not None:
            return self.sw
        mode = (mode or os.environ.get("SW_CONNECT_MODE") or "auto").strip().lower()
        t0 = time.time()
        try:
            import pythoncom
            pythoncom.CoInitialize()
        except Exception:
            pass

        running = bool(self._sw_pids())
        sw = None
        how = None

        if running:
            try:
                sw = self._attach()
                how = "attached"
            except Exception as e:
                _log("attach failed: %r" % (e,))
                if mode == "attach":
                    raise RuntimeError("已检测到 SW 进程，但 COM 附加失败：%r。"
                                       "常见原因：SW 正被其它自动化客户端占用、或停在模态对话框。" % (e,))
        if sw is None and mode != "attach":
            if not running:
                self._spawn_sw()
            # 启动后 ROT 注册需要几秒，重试附加
            for _ in range(20):
                try:
                    sw = self._attach()
                    how = "attached-after-launch"
                    break
                except Exception:
                    time.sleep(1.5)
            if sw is None:
                # 最后兜底：老路径（Dispatch），界面可能仍是白首页，但至少能干活
                _log("fallback to Dispatch")
                sw = swapi.get_sw()
                how = "dispatch"
        if sw is None:
            raise RuntimeError("SolidWorks 连接失败（附加与启动均未成功）。")

        self.sw = sw
        try:
            sw.Visible = True
        except Exception:
            pass
        if how == "dispatch":
            try:
                swapi._show_main_window(True)
            except Exception:
                pass
        _log("connected(%s) in %.1fs" % (how, time.time() - t0))
        self._connect_mode = how
        # 每次连上都先把盖住界面的 CEF 首页隐藏掉（"整片白"的真正原因）
        self._hide_start_page()
        return sw

    def t_attach(self, a):
        """只附加，不启动。用户自己打开 SW 后用这个。"""
        self._require_lock()
        pids = self._sw_pids()
        if not pids:
            return {"ok": False, "code": "SW_NOT_RUNNING",
                    "error": "没有检测到 SLDWORKS.exe 进程。",
                    "hint": "请手动打开 SolidWorks（双击图标，等首页完全出来），再调 sw_attach。"}
        t0 = time.time()
        try:
            sw = self._attach()
        except Exception as e:
            return {"ok": False, "code": "ATTACH_FAILED", "error": repr(e),
                    "hint": "SW 可能停在对话框上；点掉后重试，或先 sw_kill 再启动。"}
        self.sw = sw
        try:
            sw.Visible = True
        except Exception:
            pass
        out = {"ok": True, "mode": "attached", "elapsed_s": round(time.time() - t0, 1),
               "pids": pids, "window": self._find_sw_window()}
        out["revision"] = _val(getattr(sw, "RevisionNumber", None))
        out["process_id"] = _val(getattr(sw, "GetProcessID", None))
        try:
            doc = sw.ActiveDoc
            out["active_doc"] = None if doc is None else {
                "title": _val(getattr(doc, "GetTitle", None)),
                "path": _val(getattr(doc, "GetPathName", None))}
        except Exception:
            pass
        return out

    def t_kill(self, a):
        """强杀所有 SLDWORKS.EXE。这是"白窗口卡死"的唯一可靠解。"""
        import subprocess
        _, swb = self._mods()
        before = swb.cmd_sw_proc()
        out = {"ok": True, "before": {"running": before.get("running"), "pids": before.get("pids")}}
        killed = []
        for pid in before.get("pids") or []:
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            killed.append({"pid": pid, "exit": r.returncode})
        self.sw = None
        self.model = None
        self.sketch_open = False
        time.sleep(2)
        after = swb.cmd_sw_proc()
        out["killed"] = killed
        out["after"] = {"running": after.get("running"), "pids": after.get("pids")}
        if after.get("running"):
            out["ok"] = False
            out["hint"] = "仍有 SW 进程存活，可能被其它用户会话占用，请用任务管理器手动结束。"
        return out

    @staticmethod
    def _sw_windows():
        """枚举本会话里所有带标题的顶层窗口（按 SW 过滤）。"""
        try:
            import ctypes
            u32 = ctypes.windll.user32
            EP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            out = []

            def cb(h, _l):
                n = u32.GetWindowTextLengthW(h)
                if n:
                    b = ctypes.create_unicode_buffer(n + 1)
                    u32.GetWindowTextW(h, b, n + 1)
                    out.append((h, b.value, bool(u32.IsWindowVisible(h))))
                return True

            u32.EnumWindows(EP(cb), 0)
            return out
        except Exception:
            return []

    @classmethod
    def _hide_start_page(cls):
        """隐藏 SW 的 CEF 首页窗口（标题正好是 "SOLIDWORKS Design"）。

        【实测 2026-11-27 · 白窗口真正原因】
          用户看到的"整片白、左上角只有 logo"不是渲染坏了，也不是卡死 ——
          它是 SW 2026 的 WebView/CEF 首页窗口：一个【独立顶层窗口】，
          内容需要联网，离线时全白，偏偏盖在主框架（含零件视图）上面。
          模型一直建得好好的，只是被这张白纸挡住了。
          处理：直接 SW_HIDE（不销毁，可逆），主框架立刻露出来。
        """
        try:
            import ctypes
            u32 = ctypes.windll.user32
            hits = [h for h, t, v in cls._sw_windows()
                    if v and t.strip().lower() == "solidworks design"]
            for h in hits:
                u32.ShowWindow(h, 0)
            if hits:
                _log("hid %d start-page window(s)" % len(hits))
            return len(hits)
        except Exception as e:
            _log("hide start page failed: %r" % (e,))
            return 0

    @classmethod
    def _front_frame(cls):
        """把 SW 主框架前置并最大化（不改变文档内容）。

        【2026-11-27 修复】裸 SetForegroundWindow 在"调用者不是前台进程"时
        会被 Windows 静默拒绝（只闪一下任务栏），必须 AttachThreadInput 借
        前台线程的输入队列 —— 这是"SW 明明在跑、用户却一直看不到"的第二因。
        """
        try:
            import ctypes
            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            cands = [(h, t) for h, t, v in cls._sw_windows()
                     if v and "solidworks" in t.lower()
                     and t.strip().lower() not in ("solidworks", "solidworks design")]
            if not cands:
                return False
            # 优先带 " - [文档]" 的主框架
            doc = [c for c in cands if " - [" in c[1]]
            h = (doc or cands)[-1][0]
            if not u32.IsZoomed(h):
                u32.ShowWindow(h, 9)
                u32.ShowWindow(h, 3)
            fg = u32.GetForegroundWindow()
            tid_fg = u32.GetWindowThreadProcessId(fg, None) if fg else 0
            tid_me = k32.GetCurrentThreadId()
            attached = False
            if tid_fg and tid_fg != tid_me:
                attached = bool(u32.AttachThreadInput(tid_me, tid_fg, True))
            u32.BringWindowToTop(h)
            u32.SetForegroundWindow(h)
            if attached:
                u32.AttachThreadInput(tid_me, tid_fg, False)
            return True
        except Exception as e:
            _log("front frame failed: %r" % (e,))
            return False

    def t_show_window(self, a):
        n = self._hide_start_page()
        ok = self._front_frame()
        time.sleep(0.5)
        return {"ok": ok, "hidden_start_pages": n,
                "windows": [t for _, t, v in self._sw_windows() if v and "solidworks" in t.lower()]}

    def _ensure_model(self):
        if self.model is None:
            raise RuntimeError("当前没有活动零件。先调 sw_new_part 新建，或 sw_open 打开已有零件。")
        return self.model

    # ── 【2026-11-27 修复】界面可见性 + 测试文档清理 ─────────────────────
    # 用户反馈两条：
    #   ① 画一个 M3 螺丝，SW 里堆了 11 个"零件N"窗口，画完也不关；
    #   ② 整个画图过程 SW 窗口全是白的，看不到建模过程。
    # ① 的根因：sw_run_script 每次都是独立子进程，谁也不知道别人建了哪些文档。
    #    解法：swapi 把新建文档登记到 STATE_DIR/owned_docs.json（跨进程），
    #    这里在脚本前后各收一次，只关"登记过且不是最终成果"的。
    # ② 的根因：SW2026 的 CEF 首页标题是 "SOLIDWORKS Design"，旧代码把它
    #    当成主窗口最大化置前；且非前台进程的 SetForegroundWindow 会被系统
    #    静默拒绝。swapi._show_main_window 已修（排除首页 + AttachThreadInput）。
    #    这里额外保证：脚本开跑前就把界面推出来，跑完再推一次。
    def _present(self, zoom=True):
        try:
            if self.swapi is None:
                return None
            return self.swapi.present_window(self.model, zoom=zoom)
        except Exception as e:
            _log("present failed: %r" % (e,))
            return None

    def _doc_titles(self):
        try:
            swapi, _ = self._mods()
            return [t for t, _p in swapi._doc_titles(self.sw)]
        except Exception as e:
            _log("doc_titles failed: %r" % (e,))
            return []

    def _tidy_docs(self, keep_titles=()):
        """关掉本工具链登记过的残留文档（用户的文件一律不动）。"""
        try:
            swapi, _ = self._mods()
            return swapi.close_stray_documents(self.sw, keep_titles=keep_titles)
        except Exception as e:
            _log("tidy_docs failed: %r" % (e,))
            return {"closed": [], "error": repr(e)}

    def _rebind_model(self):
        """收尾关文档之后，self.model 可能指向一个【已关闭】的文档。

        COM 句柄指向已关闭文档时，后续调用大多抛异常或静默返回 None，
        表现成"下一步什么都做不了，但就是看不出哪里错"。这里重新校准：
        文档还在 → 不动；被关了 → 先按路径试着重新绑，绑不上就解绑成
        None，让下一个工具明确报「没有活动模型」，而不是给一堆莫名报错。
        """
        if self.model is None:
            return
        try:
            title = self.model.title
            path = self.model.path
        except Exception:
            self.model = None
            return
        try:
            titles = [t for t, _p in (self._doc_titles() or [])]
        except Exception:
            return
        if title and title in titles:
            return
        if path:
            try:
                again = self.swapi.from_path(self.sw, path)
                if again is not None:
                    _log("model rebind: 按路径重新绑定 %r" % (title,))
                    self.model = again
                    return
            except Exception:
                pass
        _log("model rebind: %r 已被关闭且无法重绑，解绑" % (title,))
        self.model = None
        self.sketch_open = False

    def _pick_default_material(self):
        """从本机真实材质库挑一个碳钢，避免默认 Q235 在本机密度=1000 的坑。"""
        if self.default_material is not None:
            return self.default_material
        env = (os.environ.get("SW_DEFAULT_MATERIAL") or "").strip()
        if env:
            self.default_material = env
            return env
        names = []
        try:
            swapi, _ = self._mods()
            names = swapi.list_materials(None, False) or []
        except Exception as e:
            _log("list_materials failed: %r" % (e,))
        prefer = ["普通碳钢", "Plain Carbon Steel", "碳钢", "合金钢", "Alloy Steel",
                  "AISI 1020", "S235JR"]
        for want in prefer:
            for n in names:
                if str(n).strip().lower() == want.lower():
                    self.default_material = str(n).strip()
                    return self.default_material
        for want in ("碳钢", "钢"):
            for n in names:
                if want in str(n):
                    self.default_material = str(n).strip()
                    return self.default_material
        self.default_material = ""          # 空串 = 交给 swapi 自己的默认逻辑
        return self.default_material

    # ══ 工具实现 ══════════════════════════════════════════════════════════
    def t_status(self, a):
        _, swb = self._mods()
        out = {"ok": True, "connected": self.sw is not None,
               "server": SERVER_NAME, "version": SERVER_VERSION,
               "tools_dir": TOOLS_DIR, "state_dir": STATE_DIR, "out_dir": OUT_DIR,
               "lock_held": self.lock_ok}
        try:
            proc = swb.cmd_sw_proc()
            out["sw_process"] = {k: proc.get(k) for k in ("running", "count", "pids")}
        except Exception as e:
            out["sw_process"] = {"error": repr(e)}
        if self.sw is not None:
            try:
                out["revision"] = _val(self.swapi._get_revision(self.sw))
            except Exception:
                pass
            try:
                doc = self.sw.ActiveDoc
                out["active_doc"] = None if doc is None else {
                    "title": _val(getattr(doc, "GetTitle", None)),
                    "path": _val(getattr(doc, "GetPathName", None))}
            except Exception as e:
                out["active_doc"] = {"error": repr(e)}
        if self.model is not None:
            try:
                out["model"] = {"title": self.model.title, "path": self.model.path}
            except Exception:
                pass
        return out

    def t_launch(self, a):
        self._require_lock()
        t0 = time.time()
        sw = self._connect(mode=a.get("mode"))
        out = {"ok": True, "connected": True, "elapsed_s": round(time.time() - t0, 1),
               "connect_mode": getattr(self, "_connect_mode", None)}
        try:
            out["revision"] = _val(self.swapi._get_revision(sw))
        except Exception:
            out["revision"] = _val(getattr(sw, "RevisionNumber", None))
        out["process_id"] = _val(getattr(sw, "GetProcessID", None))
        out["window"] = self._find_sw_window()
        out["default_material"] = self._pick_default_material()
        return out

    def t_new_part(self, a):
        self._require_lock()
        sw = self._connect()
        # 新建会先关掉当前文档（CloseDoc 语义 = 不保存直接关），
        # 未保存的改动会静默消失。必须把它回报出去，否则调用方会以为
        # 自己还在原文档上继续改。
        closed_prev = None
        if self.model is not None:
            try:
                closed_prev = str(self.model.title)
            except Exception:
                closed_prev = "?"
            try:
                self.model.close()          # 只关本进程持有的那个文档
            except Exception:
                pass
            self.model = None
        # 顺手把之前几轮脚本留下的测试零件收掉，避免窗口越堆越多
        tidied = self._tidy_docs()
        material = a.get("material")
        if material is None:
            material = self._pick_default_material() or None
        density = a.get("density")
        m = self.swapi.new_part(sw, material=material, density=density)
        self.model = m
        self.sketch_open = False
        self._hide_start_page()
        self._present()
        out = {"ok": True, "title": m.title, "requested_material": material,
               "material_source": getattr(m, "_material_source", None)}
        if closed_prev:
            out["closed_previous"] = closed_prev
        if tidied.get("closed"):
            out["closed_stray_docs"] = tidied["closed"]
        try:
            out["material_applied"] = m.get_material()
        except Exception as e:
            out["material_applied"] = {"error": repr(e)}
        return out

    def t_sketch(self, a):
        self._require_lock()
        m = self._ensure_model()
        plane = a.get("plane") or "Front Plane"
        face = a.get("face_point")
        if face:
            m.begin_sketch_on_face(float(face[0]), float(face[1]), float(face[2]))
            ref = "face%s" % (tuple(face),)
        else:
            m.begin_sketch(plane)
            ref = plane
        self.sketch_open = True
        n = 0
        detail = []
        area = 0.0                     # 轮廓面积 mm²（供 cut 反算实测切深）
        arc_pts = []                   # 已画圆弧的端点（mm），用于闭合判定
        for s in (a.get("shapes") or []):
            kind = str(s.get("type") or "").lower()
            if kind == "rect":
                w, h = float(s["w"]), float(s["h"])
                m.rect(float(s.get("cx", 0)), float(s.get("cy", 0)), w, h)
                area += abs(w * h)
            elif kind == "circle":
                r = float(s["r"])
                m.circle(float(s.get("cx", 0)), float(s.get("cy", 0)), r)
                area += math.pi * r * r
            elif kind == "line":
                m.line(float(s["x1"]), float(s["y1"]), float(s["x2"]), float(s["y2"]))
            elif kind == "polyline":
                pts = [tuple(map(float, p)) for p in s["points"]]
                close = bool(s.get("close", True))
                # 【圆弧闭合判定】折线两端都已搭在圆弧端点上（圆弧把轮廓
                # 封住了）→ 禁用自动闭合。否则 polyline 会再画一条与圆弧
                # 重合的弦线，轮廓自相交，extrude/cut 必失败（真机实测）。
                if close and arc_pts and len(pts) >= 2:
                    def _touches_arc_end(p):
                        return any(abs(p[0] - q[0]) + abs(p[1] - q[1]) < 0.05
                                   for q in arc_pts)
                    if _touches_arc_end(pts[0]) and _touches_arc_end(pts[-1]):
                        close = False
                m.polyline(pts, close)
                if close and len(pts) >= 3:
                    _s = 0.0
                    for i in range(len(pts)):
                        x1, y1 = pts[i]
                        x2, y2 = pts[(i + 1) % len(pts)]
                        _s += x1 * y2 - x2 * y1
                    area += abs(_s) / 2.0
            elif kind == "arc":
                rr = float(s["r"])
                sd, ed = float(s.get("start_deg", 0)), float(s.get("end_deg", 90))
                cx0, cy0 = float(s.get("cx", 0)), float(s.get("cy", 0))
                m.arc(cx0, cy0, rr, sd, ed)
                # 记录端点，供后续 polyline 的闭合判定
                a0, a1 = math.radians(sd), math.radians(ed)
                arc_pts.append((cx0 + rr * math.cos(a0), cy0 + rr * math.sin(a0)))
                arc_pts.append((cx0 + rr * math.cos(a1), cy0 + rr * math.sin(a1)))
                # 面积贡献：按扇形近似（弧+到圆心的两条线围成的扇区）。
                # 作为切深估算足够；真实闭合轮廓面积以体积对账为准。
                _d = (ed - sd) % 360.0
                area += 0.5 * math.radians(_d) * rr * rr
            elif kind == "centerline":
                m.centerline(float(s["x1"]), float(s["y1"]), float(s["x2"]), float(s["y2"]))
            else:
                raise ValueError("不认识的 shape.type: %r（支持 rect/circle/line/"
                                 "polyline/arc/centerline）" % (kind,))
            n += 1
            detail.append(kind)
        # ── 【新增 2026-11-28】把轮廓面积和【草图真实挂载面】回传 ──────────
        # profile_area_mm2 让 sw_cut 能算出"实测切深 = 去料体积 / 面积"；
        # sketch_frame 解决"sketch_on 只是回显入参、实际可能挂到别的面"——
        #   本次实测 begin_sketch_on_face 会把点按圆柱坐标解释（日志出现
        #   `圆柱侧面草图 … θ=-102°`），草图被甩到别处而回执仍写 face(...)。
        self._profile_area_mm2 = area
        frame = _sketch_frame(m) if self.sketch_open else None
        if a.get("end"):
            m.end_sketch()
            self.sketch_open = False
        out = {"ok": True, "sketch_on": ref, "shapes": n, "kinds": detail,
               "sketch_open": self.sketch_open}
        if area > 0:
            out["profile_area_mm2"] = round(area, 3)
        if frame is not None:
            out["sketch_frame"] = frame
            if face:
                miss = _plane_miss_mm(frame, face)
                if miss is not None and miss > 1.0:
                    out.setdefault("warnings", []).append(
                        "草图没落在你指定的面上：请求点 %s 到实际草图平面 %.2fmm"
                        "（实际原点 %s，法向 %s）。begin_sketch_on_face 会挑错面，"
                        "建议改用与目标面重合的偏移基准面，或换面内另一处点重试。"
                        % (list(face), miss, frame.get("origin_mm"),
                           frame.get("normal")))
        return out

    def _close_sketch_if_open(self):
        if self.sketch_open and self.model is not None:
            self.model.end_sketch()
            self.sketch_open = False

    def _safe_exit_sketch(self, m=None):
        """确保退出草图模式，且【只在实际处于草图时】才发退出指令。

        ⚠️ InsertSketch(False) 是【切换】语义：不在草图时调用会反而【进入】
        草图，把状态搞得更糟。所以必须先查 ActiveSketch。
        这个保护是必须的 —— 批量建孔的循环中途失败会把 SW 卡在草图模式，
        之后每一步 API 都失败并触发连续系统提示音（实际踩过一次）。
        """
        try:
            m = m or self._ensure_model()
            if m.skm.ActiveSketch is not None:
                m.skm.InsertSketch(False)
            self.sketch_open = False
        except Exception as e:
            _log("safe_exit_sketch failed: %r" % (e,))

    # ── 【P0-1】特征校验基础设施 ──────────────────────────────────────────
    def _feat_names(self, model=None):
        """当前零件特征树里所有特征的【真实名字】（顺序即特征树顺序）。

        【坑】不要用 swapi.early(f, "IFeature").Name 取名：实测在 MCP
        进程里（gen_py 缓存状态与独立脚本不同）会抛
        com_error「找不到成员。」，被 except 吞掉后整个列表变空 ——
        于是 _FeatureTxn 认为"特征数没增加"，把成功的建模判成失败。
        GetFeatures 返回的是 CDispatch，直接取 .Name 属性即可，用 _val
        兼容"属性/无参方法"两种形态。
        """
        model = model or self.model
        out = []
        if model is None:
            return out
        # 允许传 SWModel 包装对象（.model 是裸 IModelDoc2）或裸 COM 文档。
        # 混用会导致 model.FeatureManager 不存在 → 静默返回空列表 →
        # _FeatureTxn 把成功的建模判成"特征数未增加"。
        try:
            inner = getattr(model, "model", None)
            if inner is not None:
                model = inner
        except Exception:
            pass
        try:
            arr = model.FeatureManager.GetFeatures(True) or []
        except Exception as e:
            _log("GetFeatures failed: %r" % (e,))
            return out
        for f in arr:
            try:
                nm = _val(getattr(f, "Name", None))
                if nm:
                    out.append(str(nm))
            except Exception:
                pass
        return out

    def _vol(self, model=None):
        """实体体积 mm³；取不到返回 None（调用方必须容忍 None）。"""
        model = model or self.model
        if model is None:
            return None
        try:
            return float(model._body_volume_mm3())
        except Exception:
            pass
        # 传进来的若是裸 COM 文档（没有 _body_volume_mm3），退回自持的包装对象
        try:
            if self.model is not None and model is not self.model:
                return float(self.model._body_volume_mm3())
        except Exception:
            pass
        return None

    def _feature_txn(self, label, expect="create"):
        return _FeatureTxn(self, label, expect)

    # ── 【UX】状态快照 / 一句话摘要 / 下一步建议 ──────────────────────────
    # 这三个东西拼成每个返回都带的「状态条」，让调用方不必反复 sw_status
    # 探路，也不必自己推下一步该调什么。
    def _snapshot(self, volume=None, feats=None):
        """当前模型状态。任何一项取不到就留 None，绝不抛异常。"""
        st = {"doc": None, "path": None, "saved": False, "features": None,
              "volume_mm3": None, "sketch_open": bool(self.sketch_open)}
        if self.model is None:
            return st
        try:
            st["doc"] = str(self.model.title)
        except Exception:
            pass
        try:
            p = str(self.model.path or "")
            if p:
                st["path"], st["saved"] = p, True
        except Exception:
            pass
        if feats is not None:
            st["features"] = feats
        else:
            try:
                st["features"] = len(self._model_features())
            except Exception:
                pass
        if volume is not None:
            try:
                st["volume_mm3"] = round(float(volume), 4)
            except (TypeError, ValueError):
                pass
        else:
            try:
                v = self._vol()
                st["volume_mm3"] = None if v is None else round(v, 4)
            except Exception:
                pass
        return st

    def _brief(self, name, a, res, st):
        """一句话说清这一调用干了什么，带关键数字。"""
        cn = _TITLES.get(name, name)
        nf = res.get("new_features") or []
        dv = res.get("delta_mm3")
        if dv is None:
            if res.get("added_mm3") is not None:
                dv = float(res["added_mm3"])
            elif res.get("removed_mm3") is not None:
                dv = -float(res["removed_mm3"])

        if name == "sw_launch":
            return "已连接 SolidWorks %s，可以开始建模" % (res.get("revision") or "")
        if name == "sw_kill":
            n = len(res.get("killed") or [])
            rest = (res.get("after") or {}).get("running")
            return "已强杀 %d 个 SLDWORKS 进程%s" % (
                n, "，但仍有残留进程需要手工结束" if rest else "，环境已清空")
        if name == "sw_close":
            if res.get("closed"):
                return "已关闭「%s」" % res["closed"]
            tidy = res.get("tidy") or {}
            names = tidy.get("closed") or []
            if names:
                return "已收掉 %d 个草稿窗口：%s" % (len(names), "、".join(map(str, names)))
            return "已关闭当前文档"
        if name == "sw_status":
            if not res.get("connected"):
                return "未连接 SolidWorks（本机没在跑，或还没 sw_launch）"
            doc = st.get("doc")
            return ("已连接 SolidWorks %s，当前零件「%s」%s"
                    % (res.get("revision") or "", doc or "无",
                       "，%s 个特征" % st["features"] if st.get("features") else ""))
        if name == "sw_new_part":
            s = "已新建零件「%s」，材质 %s" % (
                res.get("title") or st.get("doc"),
                (res.get("material_applied") or {}).get("name")
                or res.get("requested_material") or "未赋值")
            if res.get("closed_previous"):
                s += "；上一个「%s」已关闭，未保存的改动已丢弃" % res["closed_previous"]
            return s
        if name == "sw_sketch":
            return "草图已画在 %s：%s 个图元%s" % (
                res.get("sketch_on"), res.get("shapes"),
                "（未结束，等拉伸/切除）" if res.get("sketch_open") else "，已结束")
        if name == "sw_helix":
            return "螺旋线「%s」已生成，可直接当扫掠路径" % (res.get("name"),)
        if name == "sw_sweep_cut":
            return "沿「%s」扫掠切除完成%s" % (
                res.get("path"),
                "" if not nf else "，新增特征 " + "、".join(nf))
        if name == "sw_measure":
            v = res.get("volume_mm3")
            return "体积 %s mm³，%s 个建模特征" % (
                "未知（取不到质量属性）" if v is None else _fmt_num(v),
                "?" if st.get("features") is None else st["features"])
        if name == "sw_save":
            fi = res.get("file") or {}
            if fi.get("exists"):
                return "已保存 %s（%s 字节，md5 %s）" % (
                    os.path.basename(fi.get("path") or ""), fi.get("size"),
                    str(fi.get("md5"))[:12])
            return "保存调用已返回，但文件未在磁盘上找到"
        if name in ("sw_edges", "sw_faces"):
            n = res.get("matched") if name == "sw_edges" else len(res.get("faces") or [])
            return "%s：命中 %s 项（索引仅对当前模型有效）" % (cn, n)
        if nf:
            s = "%s完成：新增特征 %s" % (cn, "、".join(nf))
            if dv is not None:
                s += "，体积变化 %s mm³" % (("+" if dv > 0 else "") + _fmt_num(dv))
            if st.get("volume_mm3") is not None:
                s += "，当前 %s mm³" % _fmt_num(st["volume_mm3"])
            return s
        return "%s完成" % cn

    def _next_steps(self, name, a, res, st):
        """下一步该干什么。最多两条，尽量带上真实参数值（边索引/特征名）。"""
        nxt = []
        if name == "sw_launch":
            nxt = ["sw_new_part 新建零件（不传 material 会自动挑碳钢）"]
        elif name == "sw_status":
            if not res.get("connected"):
                nxt = ["还没连上 SolidWorks：sw_launch（冷启动 20~120 秒）"]
            elif st.get("doc") is None:
                nxt = ["已连接但没有活动零件：sw_new_part 或 sw_open"]
        elif name == "sw_new_part":
            nxt = ["sw_sketch 画第一个草图，例如 shapes=[{type:'circle', r:3}]"]
        elif name == "sw_open":
            nxt = ["sw_measure 先核对体积/特征，确认打开的是对的那个零件"]
        elif name == "sw_sketch":
            if res.get("sketch_open"):
                nxt = ["草图未结束：sw_extrude(depth=…) 或 sw_cut(…)（会自动结束草图）"]
            else:
                nxt = ["接 sw_extrude(depth=…) 或 sw_cut(…)"]
        elif name == "sw_helix":
            nxt = ["sw_sweep_cut(path=%r, profile=[…]) 沿它切牙型" % (res.get("name"),)]
        elif name in ("sw_extrude", "sw_cut", "sw_hole", "sw_sweep_cut",
                      "sw_mirror", "sw_pattern_linear", "sw_pattern_circular",
                      "sw_hole_circle", "sw_hole_linear"):
            nxt = ["sw_measure 核对体积与理论值"]
        elif name in ("sw_chamfer", "sw_fillet"):
            nxt = ["倒角/圆角会改变边索引：再选边前先重新 sw_edges",
                   "sw_measure 复核体积"]
        elif name == "sw_edges":
            rows = res.get("edges") or []
            if rows:
                idx = [r.get("i") for r in rows[:8]]
                nxt = ["拿索引去用：sw_chamfer(width=…, edges=%s) / "
                       "sw_fillet(radius=…, edges=%s)" % (idx, idx)]
            else:
                nxt = ["没有命中：放宽过滤条件，或 sw_edges(all=true) 看全部"]
        elif name == "sw_faces":
            nxt = ["选面画草图：sw_sketch(face_point=[x,y,z])，点取该面内的任意一点"]
        elif name == "sw_measure":
            nxt = ["尺寸核对无误就 sw_save(verify=true)；还要细化继续 sw_chamfer/sw_fillet"]
        elif name == "sw_save":
            nxt = ["需要图纸再 sw_drawing；需要 PDF/DXF 用 sw_export"]
        elif name == "sw_kill":
            nxt = ["sw_launch 重新拉起 SolidWorks"]
        if st.get("sketch_open") and name != "sw_sketch":
            nxt.append("注意：当前有未结束的草图，几何操作前先让它结束")
        return nxt[:2]

    def _draw_shapes(self, m, shapes):
        """按 sw_sketch 的同一套 shape 语义绘制图元，返回绘制过的 kind 列表。

        抽出来是为了让 sw_sweep_cut 能复用轮廓绘制能力，而不必让调用方
        先画草图再单独调一次扫掠。
        """
        kinds = []
        for s in (shapes or []):
            kind = str(s.get("type") or "").lower()
            if kind == "rect":
                m.rect(float(s.get("cx", 0)), float(s.get("cy", 0)),
                       float(s["w"]), float(s["h"]))
            elif kind == "circle":
                m.circle(float(s.get("cx", 0)), float(s.get("cy", 0)), float(s["r"]))
            elif kind == "line":
                m.line(float(s["x1"]), float(s["y1"]), float(s["x2"]), float(s["y2"]))
            elif kind == "polyline":
                m.polyline([tuple(map(float, p)) for p in s["points"]],
                           bool(s.get("close", True)))
            elif kind == "arc":
                m.arc(float(s.get("cx", 0)), float(s.get("cy", 0)), float(s["r"]),
                      float(s.get("start_deg", 0)), float(s.get("end_deg", 90)))
            elif kind == "centerline":
                m.centerline(float(s["x1"]), float(s["y1"]),
                             float(s["x2"]), float(s["y2"]))
            else:
                raise ValueError("不认识的 shape.type: %r（支持 rect/circle/line/"
                                 "polyline/arc/centerline）" % (kind,))
            kinds.append(kind)
        return kinds

    def t_extrude(self, a):
        self._require_lock()
        m = self._ensure_model()
        self._close_sketch_if_open()
        with self._feature_txn("拉伸", expect="add") as tx:
            m.extrude(float(a.get("depth", 10)),
                      symmetric=bool(a.get("symmetric", False)),
                      draft_deg=float(a.get("draft_deg", 0)))
        out = {"ok": True, "extrude_mm": a.get("depth", 10),
               "new_features": tx.new}
        if tx.dv is not None:
            out["added_mm3"] = round(-tx.dv, 4)
        try:
            out["body_box_mm"] = m.body_box_mm()
        except Exception as e:
            out["body_box_mm"] = {"error": repr(e)}
        return out

    def t_revolve(self, a):
        """旋转凸台：当前草图（轮廓 + centerline 旋转轴）绕轴旋转成实体。

        底层 m.revolve 自带【绕错轴防呆】（包围盒形态校验）与多签名重试，
        这里只负责事务（体积对账）与参数透传。
        """
        self._require_lock()
        m = self._ensure_model()
        self._close_sketch_if_open()
        angle = float(a.get("angle_deg", 360))
        expect = a.get("expect")
        expect_cyl = None
        if isinstance(expect, (list, tuple)) and len(expect) == 2:
            expect_cyl = (float(expect[0]), float(expect[1]))
        with self._feature_txn("旋转", expect="add") as tx:
            m.revolve(angle_deg=angle, cut=False, expect_cylinder=expect_cyl)
        out = {"ok": True, "angle_deg": angle, "new_features": tx.new}
        if tx.dv is not None:
            out["added_mm3"] = round(-tx.dv, 4)
        try:
            out["body_box_mm"] = m.body_box_mm()
        except Exception as e:
            out["body_box_mm"] = {"error": repr(e)}
        return out

    def t_plane(self, a):
        """创建偏移基准面。成功后 sw_sketch 直接传 plane=<返回的 plane 名>。"""
        self._require_lock()
        m = self._ensure_model()
        self._close_sketch_if_open()
        base = str(a.get("base_plane") or "Front Plane")
        off = float(a.get("offset_mm", 0))
        res = m._make_offset_plane(base, off)
        if not res.get("ok"):
            return {"ok": False, "code": "OP_FAILED",
                    "error": res.get("error") or "InsertRefPlane 失败",
                    "hint": "换一个 base_plane，或减小/反向 offset_mm 重试",
                    "detail": res}
        out = {"ok": True, "plane": res.get("name"),
               "base_plane": base, "offset_mm": off}
        # 验证新面能按名选中（select_plane 已支持动态面名）——
        # 能选中 = 下一步 sw_sketch(plane=名) 才可靠，提前把话说死。
        try:
            if m.select_plane(res.get("name")):
                out["sketch_ready"] = True
                try:
                    m.model.ClearSelection2(True)
                except Exception:
                    pass
            else:
                out["sketch_ready"] = False
                out["hint"] = ("面已建出但按名选不中；先 sw_faces 看面，或用 "
                               "sw_run_script 走 begin_sketch_on_feature 兜底")
        except Exception as e:
            out["sketch_ready"] = None
            out["select_error"] = repr(e)
        return out

    def _sketch_seg_count(self, feat):
        """特征是不是草图特征；是则返回段数，不是返回 None。

        必须走 _com_get：GetSpecificFeature2 在晚绑定下是【属性】，
        直接加括号调用会 TypeError("tuple not callable") → 被吞成 None，
        所有草图都会被误判为"非草图"（真机实测踩过）。
        """
        if feat is None:
            return None
        try:
            s = self.swapi._com_get(feat, "GetSpecificFeature2")
        except Exception:
            try:
                s = feat.GetSpecificFeature2
                if callable(s):
                    s = s()
            except Exception:
                return None
        if s is None:
            return None
        try:
            segs = self.swapi._com_get(s, "GetSketchSegments")
            return 0 if segs is None else len(segs)
        except Exception:
            pass
        try:
            return int(self.swapi._com_get(s, "GetSketchSegmentCount2"))
        except Exception:
            pass
        try:
            if hasattr(s, "GetSketchSegments"):
                segs = s.GetSketchSegments()
                return 0 if segs is None else len(segs)
        except Exception:
            pass
        return None

    # 不会消费草图的特征树节点类型（本机 SW2026 实测词汇表：
    # 草图特征 = ProfileFeature，拉伸凸台 = Extrusion）
    _NON_CONSUMER_TYPES = {
        "ProfileFeature", "Sketch", "RefPlane", "RefAxis",
        "OriginProfileFeature", "HistoryFolder", "FavoriteFolder",
        "SelectionSetFolder", "SensorFolder", "DocsFolder", "DetailCabinet",
        "InkMarkupFolder", "EnvFolder", "SolidBodyFolder",
        "SurfaceBodyFolder", "CommentsFolder", "EqnFolder",
        "MaterialFolder", "ConfigTableFolder",
    }

    _BUILTIN_PLANE_KEYS = ("Front", "前视", "Top", "上视", "俯视", "Right", "右视",
                           "Back", "后视", "Bottom", "下视", "Left", "左视")

    def t_cleanup(self, a):
        """大扫除：删掉失败切除留下的孤儿草图，隐藏自建的偏移基准面。

        孤儿判定（树序启发式）：草图特征在其【之后】不存在任何消费型
        特征（Extrusion/Cut/Revolution/...）→ 孤儿。
        被消费过的草图绝不会动 —— 本机 IFeature 没有 GetConsumers 成员
        （实测 -2147352573），树序是唯一可靠信号：SW 总把消费草图的特征
        紧跟在被消费草图后面。

        dry_run=true 只报告不动手，先看清单再删。
        """
        self._require_lock()
        m = self._ensure_model()
        dry = bool(a.get("dry_run", False))
        consumed = set(getattr(m, "_consumed_sketches", None) or [])
        active = None
        try:
            sk = m.skm.ActiveSketch
            active = str(sk.Name) if sk is not None else None
        except Exception:
            pass

        _cg = self.swapi._com_get
        feats = []
        try:
            for f in (m.fm.GetFeatures(True) or []):
                try:
                    feats.append((str(_cg(f, "Name")),
                                  str(_cg(f, "GetTypeName2")),
                                  self._sketch_seg_count(f)))
                except Exception:
                    feats.append(("", "", None))
        except Exception as e:
            return {"ok": False, "code": "COM_UNSUPPORTED",
                    "error": "枚举特征树失败: %r" % (e,),
                    "hint": "调 sw_status 看连接状态后重试"}

        orphans, planes = [], []
        for i, (fname, ftype, segs) in enumerate(feats):
            # 只把「ProfileFeature」类型的草图特征当孤儿候选。
            # 原点（OriginProfileFeature）的 GetSpecificFeature2 也返回带
            # 3 段的基准草图，若不按类型守卫会被误删（真机踩过）。
            if (ftype == "ProfileFeature" and segs is not None
                    and fname not in consumed and fname != active):
                later_consumer = any(t not in self._NON_CONSUMER_TYPES
                                     for (_n, t, _s) in feats[i + 1:])
                if not later_consumer:
                    orphans.append((fname, segs))
            if ftype == "RefPlane" and fname:
                if not any(k in fname for k in self._BUILTIN_PLANE_KEYS):
                    planes.append(fname)

        out = {"ok": True, "orphan_sketches": [o[0] for o in orphans],
               "stray_planes": planes, "dry_run": dry}
        if dry:
            out["note"] = "dry_run 预览，未做任何改动。去掉 dry_run 再调一次即执行。"
            return out

        deleted, delete_fail = [], []
        for fname, _segs in orphans:
            try:
                m.model.ClearSelection2(True)
                if m.model.SelectByID(fname, "SKETCH", 0.0, 0.0, 0.0):
                    m.model.EditDelete()
                    deleted.append(fname)
                else:
                    delete_fail.append(fname)
            except Exception as e:
                delete_fail.append("%s(%r)" % (fname, e))
        hidden, hide_fail = [], []
        for fname in planes:
            try:
                m.model.ClearSelection2(True)
                if m.model.SelectByID(fname, "PLANE", 0.0, 0.0, 0.0):
                    m.model.BlankRefGeom()
                    hidden.append(fname)
                else:
                    hide_fail.append(fname)
            except Exception as e:
                hide_fail.append("%s(%r)" % (fname, e))
        try:
            m.model.ClearSelection2(True)
        except Exception:
            pass
        out.update({"deleted_sketches": deleted, "hidden_planes": hidden})
        if delete_fail:
            out["delete_fail"] = delete_fail
        if hide_fail:
            out["hide_fail"] = hide_fail
        if not deleted and not hidden:
            out["note"] = "没有需要清理的东西（特征树已经是干净的）。"
        return out


    def t_cut(self, a):
        self._require_lock()
        m = self._ensure_model()
        self._close_sketch_if_open()
        with self._feature_txn("切除", expect="remove") as tx:
            m.cut(float(a.get("depth", 10)),
                  through=bool(a.get("through", False)),
                  flip=bool(a.get("flip", False)))
        out = {"ok": True, "new_features": tx.new}
        if tx.dv is not None:
            out["removed_mm3"] = round(tx.dv, 4)
        # ── 【新增 2026-11-28】实测切深回执 ────────────────────────────────
        # 本机 worst case：同一个 depth=6，一次切掉 13×4.6×3=179.4（实际 3mm），
        # 另一次切掉 6×π×0.8²×6=72.38（实际 6mm）。d1=d2=d 是"两侧各一份"，
        # 碰到实体边界会提前截止，所以请求深度 ≠ 实际深度。
        # 调用方以前只能拿 removed_mm3 手算体积反推，这里直接给出来。
        area = getattr(self, "_profile_area_mm2", None)
        want = float(a.get("depth", 10))
        if tx.dv is not None and area and area > 1e-9:
            depth_meas = tx.dv / area
            out["profile_area_mm2"] = round(area, 3)
            out["cut_depth_measured_mm"] = round(depth_meas, 3)
            if not a.get("through") and want > 0:
                ratio = depth_meas / want
                out["cut_depth_ratio"] = round(ratio, 3)
                if ratio < 0.7 or ratio > 1.6:
                    out.setdefault("warnings", []).append(
                        "实测切深 %.3fmm ≠ 请求深度 %.1fmm（比值 %.2f）："
                        "本机 cut() 的 d1/d2 是两侧各一份，遇实体边界会提前截止。"
                        "需要确定性深度时改用加料/两段切。" % (depth_meas, want, ratio))
        self._profile_area_mm2 = None
        try:
            out["body_box_mm"] = m.body_box_mm()
        except Exception as e:
            out["body_box_mm"] = {"error": repr(e)}
        return out

    def t_hole(self, a):
        self._require_lock()
        m = self._ensure_model()
        depth = a.get("depth")
        with self._feature_txn("打孔", expect="remove") as tx:
            m.bore(float(a["diameter"]),
                   None if depth is None else float(depth),
                   axis=str(a.get("axis") or "Z"),
                   through=bool(a.get("through", depth is None)),
                   cx=float(a.get("cx", 0.0)), cy=float(a.get("cy", 0.0)),
                   plane=a.get("plane"))
        out = {"ok": True, "new_features": tx.new}
        if tx.dv is not None:
            out["removed_mm3"] = round(tx.dv, 4)
            r = float(a["diameter"]) / 2.0
            if r > 0:
                # 实测孔深（avg）= 去料 / 圆面积：一个数就能看出"是否真按 depth 打"
                out["hole_depth_measured_mm"] = round(tx.dv / (math.pi * r * r), 3)
        try:
            out["body_box_mm"] = m.body_box_mm()
        except Exception as e:
            out["body_box_mm"] = {"error": repr(e)}
        return out

    # ══ 【P1-1】螺旋线 / 扫掠切除 / 测量 ══════════════════════════════════
    def t_helix(self, a):
        """在基准面或偏移基准面上画圆并生成螺旋线，返回可用于扫掠的特征名。

        实现照搬本项目已实测成功的路径（见 output/nut_internal_thread7.py）：
        草图 → end_sketch → 按【草图名】选中 → IModelDoc2::InsertHelix 十参。
        注意 InsertHelix 在 IModelDoc2 上而不是 FeatureManager 上，
        Height/Pitch 单位为【米】。
        """
        self._require_lock()
        m = self._ensure_model()
        model = m.model
        swapi, _ = self._mods()
        NULL = swapi._null_dispatch()

        radius = float(a["radius"])
        pitch = float(a["pitch"])
        if pitch <= 0:
            raise ValueError("pitch 必须 > 0")
        if a.get("height") is not None:
            height = float(a["height"])
            turns = height / pitch
        elif a.get("turns") is not None:
            turns = float(a["turns"])
            height = turns * pitch
        else:
            raise ValueError("height 与 turns 至少给一个")
        if height <= 0:
            raise ValueError("height 必须 > 0（当前算出 %s）" % height)

        plane = a.get("plane") or "Front Plane"
        offset = float(a.get("offset_mm") or 0.0)
        cx, cy = float(a.get("cx") or 0.0), float(a.get("cy") or 0.0)
        helix_name = None

        with self._feature_txn("螺旋线") as tx:
            if abs(offset) > 1e-9:
                rp = m._make_offset_plane(plane, offset)
                if not rp.get("ok"):
                    raise RuntimeError("建偏移基准面失败（%s, offset=%s）：%s"
                                       % (plane, offset, rp.get("error")))
                m.begin_sketch_on_feature(rp["feature"])
            else:
                m.begin_sketch(plane)
            m.circle(cx, cy, radius)
            m.end_sketch()
            sk = getattr(m, "_active_sketch_name", None)
            if not sk:
                raise RuntimeError("草图名取不到（_active_sketch_name 为空），"
                                   "InsertHelix 需要先选中草图，无法继续")
            model.ClearSelection2(True)
            if not model.Extension.SelectByID2(sk, "SKETCH", 0, 0, 0, False, 0, NULL, 0):
                raise RuntimeError("选不中螺旋线草图 %r（SW 会报『非选择性的参数』）" % sk)
            model.InsertHelix(
                bool(a.get("reverse", False)),
                bool(a.get("clockwise", False)),
                bool(a.get("tapered", False)),
                bool(a.get("outward", False)),
                2,                                    # swHelixDefinedByHeightAndPitch
                height / 1000.0,                      # m
                pitch / 1000.0,                       # m
                turns,
                float(a.get("taper_deg") or 0.0),
                float(a.get("start_angle_deg") or 0.0))
        model.ClearSelection2(True)
        # 注意：tx.new 是在 __exit__ 里才填充的，只能在 with 块外读
        for n in tx.new:
            if "螺旋" in n or "helix" in n.lower():
                helix_name = n
        out = {"ok": True, "name": helix_name, "new_features": tx.new,
               "radius_mm": radius, "pitch_mm": pitch,
               "height_mm": round(height, 4), "turns": round(turns, 4),
               "plane": plane, "offset_mm": offset,
               "next": "把这个 name 传给 sw_sweep_cut 的 path 参数"}
        if helix_name is None:
            out["warning"] = ("新增特征里没有名字含『螺旋/helix』的项，"
                              "请用 sw_measure 看 features 确认实际名字")
        return out

    def t_sweep_cut(self, a):
        """画轮廓 → 沿指定路径特征扫掠切除。

        【关键实测结论，已固化在实现里】
          · InsertCutSwept4 的选择标记是 轮廓=1、路径=4；写反会永远静默
            返回 None（不是报错，是 None），只靠异常判断查不出来。
          · 路径必须按【特征名 + REFERENCECURVES】精确选择；空名配
            "HELIX" 类型虽然返回 True，但选中的不是那个对象，同样静默失败。
          · 判定成功只看体积是否真的减小，不看返回值。
        """
        self._require_lock()
        m = self._ensure_model()
        model = m.model
        swapi, _ = self._mods()
        NULL = swapi._null_dispatch()

        path_name = a.get("path")
        if not path_name:
            raise ValueError("path 必填：传螺旋线/曲线的特征名（用 sw_measure 的 "
                             "features 字段查）")
        plane = a.get("profile_plane") or "Top Plane"

        self._close_sketch_if_open()
        before_n = len(self._feat_names(model))
        m.begin_sketch(plane)
        self._draw_shapes(m, a.get("profile") or [])
        m.end_sketch()
        pn = getattr(m, "_active_sketch_name", None)
        if not pn:
            raise RuntimeError("轮廓草图名取不到，无法选中轮廓")

        types = a.get("path_types") or ["REFERENCECURVES", "SKETCH", "HELIX",
                                        "EXTSKETCHSEGMENT"]
        tries, picked, dv_ok = [], None, None
        for ptype in types:
            model.ClearSelection2(True)
            sa = model.Extension.SelectByID2(pn, "SKETCH", 0, 0, 0, False, 1, NULL, 0)
            sb = model.Extension.SelectByID2(str(path_name), str(ptype), 0, 0, 0,
                                             True, 4, NULL, 0)
            rec = {"path_type": ptype, "profile_selected": bool(sa),
                   "path_selected": bool(sb)}
            if not (sa and sb):
                tries.append(rec)
                continue
            v0 = self._vol()
            feat = None
            try:
                feat = model.FeatureManager.InsertCutSwept4(
                    bool(a.get("reverse", False)), bool(a.get("flip", False)), 0,
                    False, True, 0, 0, False, 0.0, 0.0, 0, 0, False, False, 0.0,
                    False, False, False, False)
            except Exception as e:
                rec["error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
                tries.append(rec)
                continue
            v1 = self._vol()
            dv = None if (v0 is None or v1 is None) else (v0 - v1)
            rec["feature_created"] = feat is not None
            rec["dv_mm3"] = None if dv is None else round(dv, 4)
            tries.append(rec)
            if feat is not None and dv is not None and dv > 1e-6:
                picked, dv_ok = ptype, dv
                break
            if feat is not None:            # 建了但没去料 → 撤掉换下一个候选
                try:
                    model.EditUndo2(1)
                except Exception:
                    pass

        model.ClearSelection2(True)
        if picked is None:
            # 把为本次扫掠建的轮廓草图撤掉，不留半成品
            undone = 0
            for _ in range(4):
                if len(self._feat_names(model)) <= before_n:
                    break
                try:
                    model.EditUndo2(1)
                    undone += 1
                except Exception:
                    break
            raise RuntimeError(
                "扫掠切除在 %d 种路径类型下都没去料。逐次结果：%s。"
                "常见原因：① 轮廓平面与路径起点不重合；② 路径起点在实体外；"
                "③ 轮廓自交或方向反了（试 reverse=true）。"
                "已撤销 %d 步，轮廓草图未保留。"
                % (len(tries), json.dumps(tries, ensure_ascii=False), undone))
        out = {"ok": True, "path": path_name, "path_type": picked,
               "profile_sketch": pn, "removed_mm3": round(dv_ok, 4),
               "tries": tries, "new_features": self._feat_names(model)[-3:]}
        try:
            out["body_box_mm"] = m.body_box_mm()
        except Exception as e:
            out["body_box_mm"] = {"error": repr(e)}
        return out

    def t_measure(self, a):
        """测量体积/质量/质心/表面积/包围盒，并列出特征名。

        这是【唯一可靠的验收手段】：体积和理论值对不上就是没做出来，
        截图看着像不等于几何对。
        """
        self._require_lock()
        m = self._ensure_model()
        model = m.model
        out = {"ok": True}
        try:
            out["body_box_mm"] = m.body_box_mm()
        except Exception as e:
            out["body_box_mm"] = {"error": repr(e)}
        v = self._vol()
        out["volume_mm3"] = None if v is None else round(v, 4)
        try:
            # GetMassProperties 在 gen_py early-binding 下可能是 bound method，
            # 也可能已被求值成 tuple；直接加括号会在后者抛
            # TypeError: 'tuple' object is not callable（实测踩到过）。
            mp = _val(model.GetMassProperties) or []
            if len(mp) >= 6:
                out["centroid_mm"] = [round(float(mp[i]) * 1000.0, 5) for i in range(3)]
                out["area_mm2"] = round(float(mp[4]) * 1e6, 4)
                out["mass_g"] = round(float(mp[5]) * 1000.0, 6)
        except Exception as e:
            out["mass_properties_error"] = repr(e)
        if out.get("mass_g") and out.get("volume_mm3"):
            try:
                out["density_kg_m3"] = round(
                    out["mass_g"] / out["volume_mm3"] * 1e6, 1)
            except Exception:
                pass
        if a.get("with_features", True):
            out["features"] = self._model_features(model)
        return out

    # 特征树里【不是建模特征】的节点类型（GetTypeName2 实测值）
    _NON_MODEL_TYPES = frozenset((
        "FavoriteFolder", "HistoryFolder", "SelectionSetFolder", "SensorFolder",
        "DocsFolder", "DetailCabinet", "InkMarkupFolder", "EnvFolder",
        "SolidBodyFolder", "SurfaceBodyFolder", "CommentsFolder", "EqnFolder",
        "MaterialFolder", "ConfigTableFolder", "RefPlane", "OriginProfileFeature",
    ))

    def _model_features(self, model=None):
        """真正的建模特征名，排除基准面/文件夹/原点/材质等树节点。

        为什么必须过滤：GetFeatures(True) 会把「历史记录、选择集、传感器、
        普通碳钢、上视基准面」一起返回。直接把这一串回显给调用方，阵列/
        镜像就会拿着垃圾名字去选特征 —— 实测因此 FeatureLinearPattern5
        直接返回 None。
        """
        model = model or self.model
        raw = getattr(model, "model", model)
        out = []
        try:
            arr = raw.FeatureManager.GetFeatures(True) or []
        except Exception:
            return out
        for f in arr:
            try:
                tp = str(self.swapi._com_get(f, "GetTypeName2"))
            except Exception:
                continue
            if tp in self._NON_MODEL_TYPES:
                continue
            try:
                nm = str(_val(getattr(f, "Name", None)) or "")
            except Exception:
                continue
            # 草图节点也是特征树里的一项，但它不是"做出来的实体特征"。
            # 数进去会让"拉伸一次"显示成 2 个特征，用户会以为多做了什么。
            if tp in ("Sketch", "ProfileFeature") or nm.startswith(
                    ("草图", "Sketch", "3D草图", "3DSketch")):
                continue
            if nm:
                out.append(nm)
        return out

    _PLANE_ALIASES = {
        "front plane": ("Front Plane", "前视基准面"),
        "top plane": ("Top Plane", "上视基准面", "俯视基准面"),
        "right plane": ("Right Plane", "右视基准面"),
        "back plane": ("Back Plane", "后视基准面"),
        "bottom plane": ("Bottom Plane", "下视基准面"),
        "left plane": ("Left Plane", "左视基准面"),
    }

    def _select_plane_append(self, plane, mark=2):
        """追加选中一个基准面（中英文名都试，再退回按特征树对象选）。

        必须 append=True：镜像/阵列要求「特征 mark=1 + 参照 mark=2」同时在
        选择集里，用 swapi.select_plane() 会 ClearSelection 把特征清掉。
        """
        m = self._ensure_model()
        NULL = self.swapi._null_dispatch()
        key = str(plane).strip().lower()
        cands = list(self._PLANE_ALIASES.get(key, ()))
        if str(plane) not in cands:
            cands.append(str(plane))
        for nm in cands:
            try:
                if m.model.Extension.SelectByID2(nm, "PLANE", 0, 0, 0,
                                                 True, mark, NULL, 0):
                    return True
            except Exception:
                pass
        # 兜底：遍历特征树里的 RefPlane 对象直接 Select2
        want = key.split()[0]
        for f in (m.model.FeatureManager.GetFeatures(True) or []):
            try:
                if str(self.swapi._com_get(f, "GetTypeName2")) != "RefPlane":
                    continue
                nm = str(_val(getattr(f, "Name", None)))
                if want in nm.lower() or str(plane) in nm:
                    if f.Select2(True, mark):
                        return True
            except Exception:
                pass
        return False

    # ══ 几何枚举 + 按【对象】选边（替代"按坐标猜"）══════════════════════
    # 旧实现只能 SelectByID2("", "EDGE", x,y,z) 按坐标选边。实机代价：
    #   ① 倒角后孔口边从 z=±1.2 变成 ±0.9113 → 旧坐标必然选不中；
    #   ② 坐标偏一点就选到相邻边；
    #   ③ 选到 0 条边也不报错 —— FeatureFillet3 直接返回 None（静默失败）。
    # 现在遍历 body 的 IEdge/IFace2，用 IEntity.Select2(Append, Mark)
    # 【按对象】精确选中，完全不依赖坐标（已在 M3 螺母上实测通过）。

    def _bodies(self):
        self._mods()
        m = self._ensure_model()
        bl = list(m.model.GetBodies2(0, 1) or [])
        if not bl:
            raise RuntimeError("当前零件没有实体；先拉伸出一个体再选边/面")
        return bl

    def _all_edges(self):
        out = []
        for b in self._bodies():
            out.extend(list(b.GetEdges() or []))
        return out

    def _all_faces(self):
        out = []
        for b in self._bodies():
            out.extend(list(b.GetFaces() or []))
        return out

    def _surf_kind(self, face):
        """面类型：plane / cylinder / cone / sphere / torus / other。

        ⚠️ 必须 early() 成 IFace2 再 GetSurface()：晚绑定下
        `_com_get(face, "GetSurface")` 抛「找不到成员」(-2147352573)，
        包装后正常。这是本机实测结论，不是推测。
        """
        try:
            s = self.swapi.early(face, "IFace2").GetSurface()
        except Exception:
            return "?"
        for n in ("IsPlane", "IsCylinder", "IsCone", "IsSphere", "IsTorus"):
            try:
                if self.swapi._com_get(s, n):
                    return n[2:].lower()
            except Exception:
                pass
        return "other"

    def _vertex_mm(self, edge, member):
        try:
            v = self.swapi._com_get(edge, member)
            p = self.swapi._com_get(v, "GetPoint")
            return [round(float(x) * 1000.0, 4) for x in list(p)[:3]]
        except Exception:
            return None

    def _edge_rows(self):
        """枚举所有边。返回的 i 是【当前模型状态】下的索引。"""
        rows = []
        for i, e in enumerate(self._all_edges()):
            row = {"i": i}
            try:
                c = self.swapi._com_get(e, "GetCurve")
                if self.swapi._com_get(c, "IsLine"):
                    row["type"] = "line"
                elif self.swapi._com_get(c, "IsCircle"):
                    row["type"] = "circle"
                    cp = list(self.swapi._com_get(c, "CircleParams"))
                    row["radius"] = round(float(cp[6]) * 1000.0, 4)
                    row["center"] = [round(float(x) * 1000.0, 4) for x in cp[:3]]
                    row["axis"] = [round(float(x), 4) for x in cp[3:6]]
                else:
                    row["type"] = "other"
            except Exception:
                row["type"] = "unknown"
            p0 = self._vertex_mm(e, "GetStartVertex")
            p1 = self._vertex_mm(e, "GetEndVertex")
            if p0:
                row["p0"] = p0
            if p1:
                row["p1"] = p1
            if p0 and p1 and "radius" not in row:
                # 闭合圆边的两端点重合，端点距离对它无意义 —— 圆一律给 radius
                row["len"] = round(((p0[0] - p1[0]) ** 2 + (p0[1] - p1[1]) ** 2
                                    + (p0[2] - p1[2]) ** 2) ** 0.5, 4)
            try:
                af = self.swapi._com_get(e, "GetTwoAdjacentFaces2")
                afl = list(af) if isinstance(af, tuple) else [af]
                row["faces"] = [self._surf_kind(f) for f in afl if f is not None]
            except Exception:
                row["faces"] = []
            rows.append(row)
        return rows

    @staticmethod
    def _match_edge(row, spec):
        """按 {type, faces[], min_len/max_len, min_radius/max_radius} 过滤一条边。"""
        if not spec:
            return True
        t = spec.get("type")
        if t and str(row.get("type", "")).lower() != str(t).lower():
            return False
        want = spec.get("faces")
        if want:
            want = [str(x).lower() for x in (want if isinstance(want, list) else [want])]
            have = list(row.get("faces") or [])
            for w in want:                 # 多重集匹配：允许要两条 plane
                if w in have:
                    have.remove(w)
                else:
                    return False
        for key, field, ge in (("min_len", "len", True), ("max_len", "len", False),
                               ("min_radius", "radius", True),
                               ("max_radius", "radius", False)):
            if spec.get(key) is None:
                continue
            val = row.get(field)
            if val is None:
                return False
            lim = float(spec[key])
            if (float(val) < lim) if ge else (float(val) > lim):
                return False
        return True

    def _select_edges(self, idx):
        """按索引精确选中边（IEntity.Select2）。返回 (成功数, 失败索引, 总边数)。"""
        edges = self._all_edges()
        m = self._ensure_model()
        m.model.ClearSelection2(True)
        ok, bad = 0, []
        for i in idx:
            if i < 0 or i >= len(edges):
                bad.append(i)
                continue
            try:
                if edges[i].Select2(True, 0):
                    ok += 1
                else:
                    bad.append(i)
            except Exception:
                bad.append(i)
        return ok, bad, len(edges)

    def _pick_edges(self, a):
        """把 edges=[索引] 或 select={过滤条件} 解析成索引列表。"""
        if a.get("edges"):
            return [int(x) for x in a["edges"]]
        spec = dict(a.get("select") or {})
        return [r["i"] for r in self._edge_rows() if self._match_edge(r, spec)]

    def t_edges(self, a):
        """列出实体的边（索引 / 类型 / 端点 / 长度 / 圆半径 / 相邻面类型）。"""
        self._require_lock()
        rows = self._edge_rows()
        spec = dict(a.get("filter") or {})
        for k in ("type", "faces", "min_len", "max_len", "min_radius", "max_radius"):
            if a.get(k) is not None:
                spec[k] = a[k]
        hit = [r for r in rows if self._match_edge(r, spec)]
        lim = int(a.get("limit") or 40)
        out = {"ok": True, "total": len(rows), "matched": len(hit),
               "edges": hit if a.get("all") else hit[:lim],
               "index_note": "索引对【当前模型状态】有效；建模改动后需重新列举"}
        if not spec:
            out["type_counts"] = {k: sum(1 for r in rows if r.get("type") == k)
                                  for k in ("line", "circle", "other")}
        if not hit:
            out["hint"] = ("没有边命中。常用选择器："
                           "type=line, faces=[plane,plane] → 两平面间的棱（如六角立柱）；"
                           "type=circle, min_radius=1 → 圆孔口")
        return out

    def t_faces(self, a):
        """列出实体的面（索引 / 曲面类型 / 面积 / 法向）。

        注意：法向只对平面有效；圆柱/锥面等返回 [0,0,0]（本机实测行为）。
        """
        self._require_lock()
        want = a.get("kind")
        rows = []
        for i, f in enumerate(self._all_faces()):
            k = self._surf_kind(f)
            row = {"i": i, "kind": k}
            try:
                row["area"] = round(float(self.swapi._com_get(f, "GetArea")) * 1e6, 4)
            except Exception:
                pass
            if k == "plane":
                try:
                    n = list(self.swapi._com_get(f, "Normal"))[:3]
                    row["normal"] = [round(float(x), 4) for x in n]
                except Exception:
                    pass
            if want and k != str(want).lower():
                continue
            rows.append(row)
        out = {"ok": True, "total": len(rows), "faces": rows}
        out["summary"] = {k: sum(1 for r in rows if r["kind"] == k)
                          for k in sorted({r["kind"] for r in rows})}
        return out

    def t_chamfer(self, a):
        """倒角。按边索引或选择器精确选中，不再按坐标猜。"""
        self._require_lock()
        self._mods()
        m = self._ensure_model()
        w = float(a["width"])
        ang = float(a.get("angle_deg") or 45)
        idx = self._pick_edges(a)
        if not idx:
            raise RuntimeError("没有选中任何边：edges 为空或 select 无命中。"
                               "先调 sw_edges 看有哪些边")
        n, bad, total = self._select_edges(idx)
        if n == 0:
            raise RuntimeError("按索引选边失败（共 %d 条边，目标 %s）。"
                               "模型可能已改动，重新调 sw_edges 取最新索引。"
                               % (total, idx))
        SW = self.swapi
        # ⚠️ 两个坑，都在真机上量出来的：
        # ① Angle 参数单位是【弧度】不是度。传 45 会被当成 45 rad，减 7 个 2π
        #    后剩 58.3°，tan=1.62 → 立方体单棱去料 16.20 而非 10.00（实测
        #    正是 16.198）；传 60 落到 198°→补角 18°→3.20；传 30 落到 279°
        #    直接失败。三点全吻合才确认是单位问题。
        # ② ChamferType 枚举：1=角度-距离，2=等距，0 会【返回非 None 但零去料】
        #    （静默失败，靠事务的体积校验才抓得住）。工程上「倒角 0.3」多数
        #    指的是等距，所以默认 equal。
        mode = str(a.get("mode") or "equal").lower()
        ang_rad = math.radians(ang)
        with self._feature_txn("倒角", expect="remove") as tx:
            if mode in ("equal", "distance", "d", "等距"):
                feat = m.fm.InsertFeatureChamfer(
                    0, 2, w * SW.MM, ang_rad, w * SW.MM, 0.0, 0.0, 0.0)
            else:
                feat = m.fm.InsertFeatureChamfer(
                    0, SW.SW_CHAMFER_ANGLE_DIST, w * SW.MM, ang_rad,
                    0.0, 0.0, 0.0, 0.0)
            if feat is None:
                raise RuntimeError(
                    "InsertFeatureChamfer 返回 None（已选中 %d 条边，mode=%s）。"
                    "常见原因：这些边不构成可倒角凸棱，或倒角宽度超过相邻面。"
                    % (n, mode))
        m.model.ClearSelection2(True)
        out = {"ok": True, "selected_edges": n, "edge_indexes": idx,
               "width_mm": w, "angle_deg": ang, "new_features": tx.new}
        if bad:
            out["skipped_edges"] = bad
        if tx.dv is not None:
            out["removed_mm3"] = round(tx.dv, 4)
        return out

    def t_fillet(self, a):
        """圆角。按边索引或选择器精确选中。

        expect 用 create 而不是 remove：凸棱圆角去料、凹边圆角加料，
        两种情况都合法，硬判去料会误伤。
        """
        self._require_lock()
        self._mods()
        m = self._ensure_model()
        r = float(a["radius"])
        idx = self._pick_edges(a)
        if not idx:
            raise RuntimeError("没有选中任何边：edges 为空或 select 无命中。"
                               "先调 sw_edges 看有哪些边")
        n, bad, total = self._select_edges(idx)
        if n == 0:
            raise RuntimeError("按索引选边失败（共 %d 条边，目标 %s）。"
                               "模型可能已改动，重新调 sw_edges 取最新索引。"
                               % (total, idx))
        SW = self.swapi
        with self._feature_txn("圆角", expect="create") as tx:
            feat = m.fm.FeatureFillet3(
                SW.SW_FILLET_UNIFORM_RADIUS, r * SW.MM, 0.0, 0.0,
                SW.SW_FILLET_SIMPLE, 0, 0, None, None, None, None, None, None, None)
            if feat is None:
                raise RuntimeError(
                    "FeatureFillet3 返回 None（已选中 %d 条边）。"
                    "常见原因：半径超过相邻面尺寸，或选中的边不相连。" % n)
        m.model.ClearSelection2(True)
        out = {"ok": True, "selected_edges": n, "edge_indexes": idx,
               "radius_mm": r, "new_features": tx.new}
        if bad:
            out["skipped_edges"] = bad
        if tx.dv is not None:
            out["removed_mm3"] = round(tx.dv, 4)   # 凹边圆角会为负（加料）
        return out

    def _feature_object(self, name):
        """按特征名取 IFeature 对象（供 Select2 精确选中）。"""
        m = self._ensure_model()
        for f in (m.model.FeatureManager.GetFeatures(True) or []):
            try:
                if str(self.swapi._com_get(f, "Name")) == str(name):
                    return f
            except Exception:
                pass
        return None

    def _select_features_by_name(self, names, mark=1):
        """选中若干特征（mark 默认 1 = 阵列/镜像的「要复制的对象」）。"""
        m = self._ensure_model()
        got, miss = [], []
        for nm in names:
            f = self._feature_object(nm)
            if f is None:
                miss.append(nm)
                continue
            try:
                if f.Select2(True, mark):
                    got.append(nm)
                else:
                    miss.append(nm)
            except Exception:
                miss.append(nm)
        return got, miss

    def t_mirror(self, a):
        """镜像特征。features=[特征名] + plane=基准面名。"""
        self._require_lock()
        self._mods()
        m = self._ensure_model()
        names = a.get("features") or []
        if isinstance(names, str):
            names = [names]
        if not names:
            raise ValueError("features 必填：要镜像的特征名（从 sw_measure 的 features 取）")
        plane = a.get("plane") or "Right Plane"
        m.model.ClearSelection2(True)
        got, miss = self._select_features_by_name(names, 1)
        if not got:
            raise RuntimeError("没选中任何特征：%s。可用特征名见 sw_measure 的 features 字段" % (names,))
        NULL = self.swapi._null_dispatch()
        okp = self._select_plane_append(plane, 2)
        if not okp:
            raise RuntimeError("选镜像面失败：%s（试 Front Plane / Top Plane / Right Plane）" % plane)
        with self._feature_txn("镜像", expect="create") as tx:
            feat = m.fm.InsertMirrorFeature2(False, True, False, False, 0)
            if feat is None:
                raise RuntimeError(
                    "InsertMirrorFeature2 返回 None。\n"
                    "⚠️ 本机 SW 2026 的镜像 API 已实测为【不可用】："
                    "IFeatureManager.InsertMirrorFeature2（5 种参数组合）与 "
                    "IPartDoc.InsertMirrorFeature 全部返回 None/False，"
                    "并已排除选择集、选择顺序、mark 标记、特征类型(ICE/标准 Cut)"
                    "四类原因 —— 属环境限制，不是参数问题。\n"
                    "替代做法：① 用 sw_run_script 循环重复创建特征（几何等效）；"
                    "② 或手工在 SW 里镜像。")
        m.model.ClearSelection2(True)
        out = {"ok": True, "mirrored": got, "plane": plane, "new_features": tx.new}
        if miss:
            out["missing"] = miss
        return out

    def t_pattern_linear(self, a):
        """线性阵列。features=[特征名] + direction=边索引或 X/Y/Z + count + spacing_mm。"""
        self._require_lock()
        self._mods()
        m = self._ensure_model()
        names = a.get("features") or []
        if isinstance(names, str):
            names = [names]
        if not names:
            raise ValueError("features 必填")
        cnt = int(a.get("count") or 2)
        sp = float(a.get("spacing_mm") or 10.0)
        cnt2 = int(a.get("count2") or 0)
        sp2 = float(a.get("spacing_mm2") or 0.0)
        m.model.ClearSelection2(True)
        got, miss = self._select_features_by_name(names, 1)
        if not got:
            raise RuntimeError("没选中任何特征：%s" % (names,))
        # 方向：边索引优先，其次临时轴 X/Y/Z
        d = a.get("direction")
        okd = False
        if isinstance(d, int) or (isinstance(d, str) and d.isdigit()):
            # 只取边对象后 append，绝不能走 _select_edges（它会 ClearSelection，
            # 把刚选好的种子特征一起清掉）
            edges = self._all_edges()
            i = int(d)
            if 0 <= i < len(edges):
                okd = bool(edges[i].Select2(True, 2))
        elif isinstance(d, str) and d.upper() in ("X", "Y", "Z"):
            NULL = self.swapi._null_dispatch()
            okd = bool(m.model.Extension.SelectByID2(
                "*" + d.upper(), "AXIS", 0, 0, 0, True, 2, NULL, 0))
        if not okd:
            raise RuntimeError("选阵列方向失败：direction=%r。给一条【线性边】的索引"
                               "（先用 sw_edges 找 type=line 的边），或 X/Y/Z。" % (d,))
        with self._feature_txn("线性阵列", expect="create") as tx:
            feat = m.fm.FeatureLinearPattern5(
                cnt, sp * self.swapi.MM, max(0, cnt2), sp2 * self.swapi.MM,
                False, False, "", "", True, False,
                False, False, False, False, False, False, False, False,
                0.0, 0.0, False, False)
            if feat is None:
                raise RuntimeError(
                    "FeatureLinearPattern5 返回 None。\n"
                    "⚠️ 本机 SW 2026 的线性阵列 API 已实测为【不可用】："
                    "FeatureLinearPattern5 / 4 / 3 / 2 / 1 全部返回 None"
                    "（4/3/2/1 报参数数目错，5 参数正确但静默返回 None），"
                    "并已排除选择集、顺序、mark、特征类型四类原因。\n"
                    "替代做法：用 sw_run_script 循环创建特征，几何结果等价。")
        m.model.ClearSelection2(True)
        out = {"ok": True, "patterned": got, "count": cnt, "spacing_mm": sp,
               "direction": d, "new_features": tx.new}
        if cnt2 > 0:
            out["count2"] = cnt2
            out["spacing_mm2"] = sp2
        if miss:
            out["missing"] = miss
        return out

    def t_pattern_circular(self, a):
        """圆阵列。features=[特征名] + axis=圆柱面索引/圆形边索引 + count + angle_deg。"""
        self._require_lock()
        self._mods()
        m = self._ensure_model()
        names = a.get("features") or []
        if isinstance(names, str):
            names = [names]
        if not names:
            raise ValueError("features 必填")
        cnt = int(a.get("count") or 4)
        total = float(a.get("angle_deg") or 360.0)
        equal = bool(a.get("equal_spacing", True))
        m.model.ClearSelection2(True)
        got, miss = self._select_features_by_name(names, 1)
        if not got:
            raise RuntimeError("没选中任何特征：%s" % (names,))
        ax = a.get("axis")
        okax = False
        if isinstance(ax, str) and ax.upper() in ("X", "Y", "Z"):
            NULL = self.swapi._null_dispatch()
            okax = bool(m.model.Extension.SelectByID2(
                "*" + ax.upper(), "AXIS", 0, 0, 0, True, 2, NULL, 0))
        elif ax is not None:
            i = int(ax)
            eds = self._all_edges()
            if 0 <= i < len(eds):
                okax = bool(eds[i].Select2(True, 2))
        if not okax:
            # 兜底：拿实体上第一个圆柱面当轴
            for f in self._all_faces():
                if self._surf_kind(f) == "cylinder":
                    try:
                        if f.Select2(True, 2):
                            okax = True
                            break
                    except Exception:
                        pass
        if not okax:
            raise RuntimeError("选旋转轴失败：axis=%r。给一个【圆柱面/圆形边】索引，"
                               "或 X/Y/Z。" % (ax,))
        # Spacing 是总角度（弧度），EqualSpacing 时表示均布跨度
        span = math.radians(total)
        with self._feature_txn("圆阵列", expect="create") as tx:
            feat = m.fm.FeatureCircularPattern5(
                cnt, span, False, "", True, equal, False, False,
                False, False, 0, 0.0, "", False)
            if feat is None:
                raise RuntimeError(
                    "FeatureCircularPattern5 返回 None。\n"
                    "⚠️ 本机 SW 2026 的圆阵列 API 已实测为【不可用】"
                    "（FeatureCircularPattern5 / 4 均返回 None），"
                    "属环境限制。替代做法：用 sw_run_script 循环创建特征。")
        m.model.ClearSelection2(True)
        out = {"ok": True, "patterned": got, "count": cnt,
               "angle_deg": total, "axis": ax, "new_features": tx.new}
        if miss:
            out["missing"] = miss
        return out

    def t_hole_circle(self, a):
        """圆周均布孔（法兰孔）。用几何循环实现，不依赖 pattern API。

        为什么要有它：本机 SW 的 FeatureCircularPattern5/4 恒返回 None
        （见 sw_pattern_circular 的说明），但"法兰圆周孔"是真实建模里
        最高频的阵列需求。逐个建孔在几何上完全等价，且每个孔都受
        _FeatureTxn 体积校验保护。
        """
        self._require_lock()
        self._mods()
        m = self._ensure_model()
        d = float(a["diameter"])
        bc = a.get("bolt_circle_radius", a.get("r"))
        if bc is None:
            raise ValueError("bolt_circle_radius 必填：孔中心所在圆的半径 mm")
        bc = float(bc)
        cnt = int(a.get("count") or 4)
        if cnt < 1:
            raise ValueError("count 至少为 1")
        start = float(a.get("start_angle_deg") or 0.0)
        depth = a.get("depth")
        axis = str(a.get("axis") or "Z")
        plane = a.get("plane")
        with self._feature_txn("圆周孔", expect="remove") as tx:
            spots = []
            try:
                for i in range(cnt):
                    ang = math.radians(start + i * 360.0 / max(cnt, 1))
                    cx = bc * math.cos(ang)
                    cy = bc * math.sin(ang)
                    m.bore(d, None if depth is None else float(depth),
                           axis=axis, through=(depth is None),
                           cx=cx, cy=cy, plane=plane)
                    spots.append([round(cx, 4), round(cy, 4)])
            finally:
                # ⚠️ 循环中途失败必须退出草图，否则 SW 停在草图模式，
                # 后续每步 API 都失败并触发连续系统提示音（实际踩过）。
                self._safe_exit_sketch(m)
        out = {"ok": True, "holes": cnt, "diameter_mm": d,
               "bolt_circle_radius_mm": bc, "centers_xy": spots,
               "new_features": tx.new}
        if tx.dv is not None:
            out["removed_mm3"] = round(tx.dv, 4)
        return out

    def t_hole_linear(self, a):
        """等间距排孔。几何循环实现，不依赖 pattern API。"""
        self._require_lock()
        self._mods()
        m = self._ensure_model()
        d = float(a["diameter"])
        cnt = int(a.get("count") or 2)
        sp = float(a.get("spacing_mm") or 10.0)
        ang = float(a.get("direction_deg") or 0.0)      # 0 = +X
        x0 = float(a.get("start_x") or 0.0)
        y0 = float(a.get("start_y") or 0.0)
        depth = a.get("depth")
        axis = str(a.get("axis") or "Z")
        plane = a.get("plane")
        dx = math.cos(math.radians(ang)) * sp
        dy = math.sin(math.radians(ang)) * sp
        with self._feature_txn("排孔", expect="remove") as tx:
            spots = []
            try:
                for i in range(cnt):
                    cx = x0 + dx * i
                    cy = y0 + dy * i
                    m.bore(d, None if depth is None else float(depth),
                           axis=axis, through=(depth is None),
                           cx=cx, cy=cy, plane=plane)
                    spots.append([round(cx, 4), round(cy, 4)])
            finally:
                self._safe_exit_sketch(m)
        out = {"ok": True, "holes": cnt, "diameter_mm": d,
               "spacing_mm": sp, "direction_deg": ang,
               "centers_xy": spots, "new_features": tx.new}
        if tx.dv is not None:
            out["removed_mm3"] = round(tx.dv, 4)
        return out

    def t_lock(self, a):
        """查看/接管 SW 实例锁（命名互斥体）。只读工具，本身不要求持锁。"""
        act = str(a.get("action") or "status").lower()
        if act not in ("status", "takeover"):
            raise ValueError("action 只支持 status / takeover")
        force_pid = a.get("force_pid")
        if act == "takeover":
            if self.lock_ok:
                out = self.lock.owner_info()
                out.update({"ok": True, "held_by_me": True,
                            "note": "本进程已持有互斥体，无需接管"})
                return out
            info = self.lock.try_takeover(force_pid)
            self.lock_ok = bool(info.get("ok"))
            info["held_by_me"] = self.lock_ok
            return info
        out = self.lock.owner_info()
        out["ok"] = True
        out["server_processes"] = self.lock.scan_servers()
        out["hint"] = ("本进程已持锁" if self.lock_ok else
                       "本进程未持锁：从 server_processes 挑出残留的那个，"
                       "用 action='takeover', force_pid=<pid> 接管")
        return out

    def t_save(self, a):
        self._require_lock()
        m = self._ensure_model()
        self._close_sketch_if_open()
        name = a.get("name") or (m.title or "未命名零件")
        path = _resolve_out(a.get("path") or name, "未命名零件", ".sldprt")
        v_before = self._vol()
        res = m.save(path)
        out = {"ok": True, "save_result": res, "file": _file_info(path)}
        side = []
        for suf in (".material.json", ".origin.json", ".pr.json"):
            cand = path + suf
            if os.path.isfile(cand):
                side.append(os.path.basename(cand))
        # SW 实际落盘的文件名可能大小写不同，补一次探测
        if not out["file"]["exists"]:
            base = os.path.splitext(path)[0]
            for ext in (".SLDPRT", ".sldprt"):
                if os.path.isfile(base + ext):
                    out["file"] = _file_info(base + ext)
                    path = base + ext
                    break
        out["sidecars"] = side
        out["path"] = path
        # ── 【P1-5】verify=True：真去磁盘重开一遍核对体积 ─────────────────
        # 只比 md5 证明不了「几何写进去了」—— 文件可能是上一个版本的原样。
        # 关掉再开、重读体积，才是"保存成功"的硬证据。
        if a.get("verify"):
            out["verify"] = self._verify_on_disk(path, v_before)
            if not out["verify"].get("ok"):
                out["ok"] = False
        return out

    def _verify_on_disk(self, path, v_before):
        """CloseDoc → OpenDoc → 读体积，核对与保存前一致。"""
        info = {"path": path, "volume_before_mm3": v_before}
        if not os.path.isfile(path):
            info.update(ok=False, error="文件不存在")
            return info
        try:
            sw = self._connect()
            title = os.path.basename(path)
            try:
                sw.CloseDoc(title)
            except Exception:
                pass
            doc = sw.OpenDoc(path, 1)
            if doc is None:
                info.update(ok=False, error="重新打开失败（OpenDoc 返回 None）")
                return info
            self.model = self.swapi.SWModel(sw, doc)
            self.sketch_open = False
            v_after = self._vol()
            info["volume_after_mm3"] = v_after
            if v_after is None or v_before is None:
                info.update(ok=False, error="体积读不到，无法核对")
            else:
                d = abs(v_after - v_before)
                info["delta_mm3"] = round(d, 6)
                info["ok"] = d < max(0.01, abs(v_before) * 1e-4)
                if not info["ok"]:
                    info["error"] = "重开后体积不一致：%s → %s mm³" % (v_before, v_after)
        except Exception as e:
            info.update(ok=False, error="%s: %s" % (type(e).__name__, e))
        return info

    def t_drawing(self, a):
        self._require_lock()
        sw = self._connect()
        part = a.get("part") or (self.model.path if self.model is not None else "")
        if not part:
            raise RuntimeError("没有可出图的零件：传 part 参数，或先 sw_save 一个零件。")
        part = part if os.path.isabs(part) else os.path.join(OUT_DIR, part)
        outp = None
        if a.get("output"):
            outp = _resolve_out(a["output"], "工程图", ".slddrw")
        return self.sw_bridge.cmd_drawing(sw, part, outp)

    def t_export(self, a):
        self._require_lock()
        sw = self._connect()
        kind = str(a.get("kind") or "").lower()
        target = a.get("target") or (self.model.path if self.model is not None else "")
        if target and not os.path.isabs(target):
            target = os.path.join(OUT_DIR, target)
        outp = None
        if a.get("output"):
            outp = a["output"] if os.path.isabs(a["output"]) else os.path.join(OUT_DIR, a["output"])
        if kind == "pdf":
            return self.sw_bridge.cmd_export_pdf(sw, target or outp)
        if kind == "dxf":
            return self.sw_bridge.cmd_dxf(sw, target, outp)
        if kind == "dwg":
            return self.sw_bridge.cmd_dwg(sw, target, outp)
        if kind in ("image", "png"):
            m = self._ensure_model()
            p = _resolve_out(outp or "视图.png", "视图", ".png")
            m.export_image(p, int(a.get("width", 1600)), int(a.get("height", 900)))
            return {"ok": True, "file": _file_info(p)}
        raise ValueError("kind 只支持 pdf / dxf / dwg / image")

    def t_screenshot(self, a):
        """截图。clean=True 时去掉选中高亮、视角归一、缩放适配。

        ── 【P1-6】关于"出干净图"的实测结论（别重复踩）────────────────────
        想把参考几何/草图从画面里隐藏，本机 SW2026 SP0.0 上这些路【全部无效】：

          · `IModelDoc2::BlankRefGeom()`     —— 官方文档说是"隐藏所有参考几何"，
                                                实测调用后画面不变，可见性仍为 True；
          · `IModelDoc2::BlankSketch()`       —— 同上；
          · `SetUserPreferenceToggle(245…)`   —— 文档级/应用级都试过，画面不变；
          · 选中基准面再 BlankRefGeom()        —— 无效；
          · `IFeature` 上根本没有可见性 API（只有 SetSuppression，会连带抑制
            基准面下的草图/螺旋线，破坏模型）；
          · 改完开关后 EditRebuild3 + GraphicsRedraw2 + 延时等刷新 —— 无效；
          · SaveBMP 与窗口抓屏两条渲染路径出来的画面一致，都是脏的。

        所以 clean 只做【确实有效】的三件事：取消选中（去掉蓝色高亮标记）、
        视角归一、缩放适配。参考几何要隐藏只能人工在「视图 > 隐藏/显示项目」
        里关一次 —— 那之后 SW 会记住，截图自然干净。
        """
        self._require_lock()
        sw = self._connect()
        p = _resolve_out(a.get("path") or "截图.png", "截图", ".png")
        clean = bool(a.get("clean", False))
        view = str(a.get("view") or "").strip().lower()
        # 只要 clean 或显式给了 view，就由我们接管视角和截图，不再委托
        # cmd_show（它内部无条件 set_view_iso，会把我们设好的视角覆盖掉）。
        take_over = clean or bool(view)
        res = None
        if take_over:
            m = self._ensure_model()
            model = m.model
            model.ClearSelection2(True)      # 去掉选中高亮
            if view in ("front", "top", "right", "back", "bottom", "left"):
                model.ShowNamedView2("*" + view.capitalize(), 1)
            elif view != "current":
                m.set_view_iso()
            m.zoom_to_fit()
            model.GraphicsRedraw2()
            res = m.screenshot(p)
            if not isinstance(res, dict):
                res = {"ok": bool(res)}
        else:
            res = self.sw_bridge.cmd_show(sw, p)
        if isinstance(res, dict):
            res.setdefault("file", _file_info(p))
            res["clean"] = clean
            if view:
                res["view"] = view
        return res

    def t_open(self, a):
        self._require_lock()
        sw = self._connect()
        path = a.get("path") or ""
        if not path:
            raise ValueError("path 必填")
        path = path if os.path.isabs(path) else os.path.join(OUT_DIR, path)
        res = self.sw_bridge.cmd_open(sw, path)
        # cmd_open 返回的 dict 里 title/path/type 是未调用的 COM 方法，
        # 直接序列化只会得到 "<method>"，把信息全丢掉；这里解成真实值。
        if isinstance(res, dict):
            try:
                res = {k: _val(v) for k, v in res.items()}
            except Exception:
                pass
        try:
            self.model = self.swapi.from_path(sw, path)
            self.sketch_open = False
        except Exception as e:
            _log("bind model failed: %r" % (e,))
        return res

    def t_list_docs(self, a):
        sw = self._connect()
        return self.sw_bridge.cmd_list(sw)

    def t_close(self, a):
        sw = self._connect()
        name = a.get("doc")
        out = {"ok": True}
        if name:
            sw.CloseDoc(name)
            out["closed"] = name
        elif a.get("unnamed"):
            # 只收"未命名 + 零件N/PartN"的草稿窗口，保留最终成果
            keep = []
            try:
                keep = [t for t, p in self.swapi._doc_titles(sw) if p]
            except Exception:
                pass
            out["tidy"] = self.swapi.close_stray_documents(
                sw, keep_titles=keep, only_owned=False, also_unnamed=True)
            self.model = self.swapi.from_active(sw) if keep else None
        else:
            res = self.sw_bridge.cmd_close(sw)
            out["close_result"] = res
        if not a.get("unnamed"):
            self.model = None
        self.sketch_open = False
        if a.get("quit"):
            res = self.swapi.close_all_and_exit(sw, True)
            out["quit_result"] = res
            self.sw = None
        return out

    def t_materials(self, a):
        swapi, _ = self._mods()
        q = (a.get("query") or "").strip()
        limit = int(a.get("limit", 60))
        names = []
        err = None
        try:
            names = swapi.list_materials(a.get("database"), bool(a.get("force", False))) or []
        except Exception as e:
            err = repr(e)
        hits = [n for n in names if (not q or q.lower() in str(n).lower())][:limit]
        out = {"ok": bool(names), "total": len(names), "hits": hits}
        if err:
            out["error"] = err
        try:
            st = swapi.gb_materials_status()
            out["gb_library"] = {"loaded": st.get("loaded"), "count": st.get("count")}
        except Exception:
            pass
        return out

    def t_run_script(self, a):
        """逃生舱：直接跑一个用 swapi 写好的建模脚本（与 调用方的 run 等价）。

        【2026-11-27 修复】脚本前后各做一次"窗口整理"：
          · 跑之前：把界面推到前台（否则用户全程只看到 WorkBuddy 或白纸）；
          · 跑之后：只保留本轮成果文档，其余本轮新建的测试零件用 QuitDoc
            关掉（不存盘、不弹框），避免"跑 11 次留 11 个窗口"。
        """
        self._require_lock()
        import subprocess
        path = a.get("path") or ""
        if not path:
            raise ValueError("path 必填")
        path = path if os.path.isabs(path) else os.path.join(OUT_DIR, path)
        if not os.path.isfile(path):
            raise RuntimeError("脚本不存在: %s" % path)
        extra = [str(x) for x in (a.get("args") or [])]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["SWMCP_ENGINEERING_ROOT"] = _ENGINEERING
        env["SWMCP_STATE_DIR"] = STATE_DIR
        # 【新增 2026-11-28】`python script.py` 只把脚本自身目录放进 sys.path，
        # cwd 不进 —— 于是脚本里 `import swapi` 直接 ModuleNotFoundError
        # （本次建模第一条脚本就死在这）。这里把 tools 目录挂到 PYTHONPATH。
        _pp = env.get("PYTHONPATH") or ""
        env["PYTHONPATH"] = (TOOLS_DIR + os.pathsep + _pp) if _pp else TOOLS_DIR
        tmo = float(a.get("timeout_s", 900))
        sw = self._connect()
        before = self._doc_titles()
        self._present(zoom=False)       # 开跑前就把 SW 界面亮出来
        t0 = time.time()
        try:
            proc = subprocess.run([sys.executable, "-u", path] + extra, cwd=TOOLS_DIR, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=tmo)
            rc = proc.returncode
            so = proc.stdout.decode("utf-8", "replace")
            se = proc.stderr.decode("utf-8", "replace")
        finally:
            # 无论成功失败都要收尾 —— 失败的脚本同样会留下半成品窗口。
            #
            # ── 【P1-3】保留集原来的致命缺陷 ─────────────────────────────
            # 旧实现 `keep.append(new_saved[-1])` 只保留【最后一个】已保存的文档。
            # 于是「毛坯.sldprt → 螺纹.sldprt」这种分步保存的脚本，前一个成果
            # 会被当场关掉；脚本中途失败、只存了半成品时更是直接全没。
            # 现在改为保留【全部】新保存的文档 + 当前活动文档。
            keep = list(before)
            try:
                after = self.swapi._doc_titles(sw)
                keep.extend([t for t, p in after if t not in keep and p])
                at = _val(getattr(sw.ActiveDoc, "GetTitle", None))
                if at and at not in keep:
                    keep.append(at)
            except Exception as e:
                _log("keep-resolve failed: %r" % (e,))
            self._tidy_docs(keep_titles=keep)
            self._rebind_model()
            self._present()
        parsed = None
        try:
            parsed = json.loads(so.strip().splitlines()[-1])
        except Exception:
            pass
        return {"ok": rc == 0, "exit_code": rc,
                "elapsed_s": round(time.time() - t0, 1),
                "parsed": parsed,
                "open_docs": self._doc_titles(),
                "stdout_tail": so[-4000:], "stderr_tail": se[-2000:]}

    # ══ 工具注册表 ═════════════════════════════════════════════════════════
    def tools(self):
        S = lambda props, req=(), **kw: {"type": "object", "properties": props,
                                         "required": list(req), **kw}
        P = lambda t, d="", **kw: {"type": t, "description": d, **kw}
        return {
            "sw_status": (self.t_status,
                          "查看 SolidWorks 连接状态、进程、当前打开的文档。只读，不会启动 SW。", S({})),
            "sw_launch": (self.t_launch,
                          "启动并连接 SolidWorks（冷启动 20~120 秒）。已连接时会直接复用。"
                          "若启动后出现「一片白窗口、只显示 logo」且迟迟不动，说明 SW 卡死了，用 sw_kill 强杀后重试。", S({})),
            "sw_kill": (self.t_kill,
                        "强杀所有 SLDWORKS.exe 并清空本会话的连接状态。"
                        "用于 SW 白窗口卡死 / COM 被占用 / 上一次调用被中断后的恢复。会丢失未保存的文档。", S({})),
            "sw_new_part": (self.t_new_part,
                            "新建零件并赋材质。不传 material 时自动从本机材质库挑一个碳钢。",
                            S({"material": P("string", "材质名，如 普通碳钢 / 45 / 6061。不传则自动挑"),
                               "density": P("number", "密度 kg/m^3，一般不用传")})),
            "sw_sketch": (self.t_sketch,
                          "在基准面或实体面上开始草图并绘制图元（矩形/圆/直线/多段线/圆弧/中心线）。"
                          "单位 mm。画完不自动拉伸，接 sw_extrude 或 sw_cut。",
                          S({"plane": P("string", "基准面：Front Plane / Top Plane / Right Plane"
                                        " 或 sw_plane 建出的面名，默认 Front Plane"),
                             "face_point": P("array", "改为在实体面上画草图时，给面上一点 [x,y,z]（mm）",
                                             items={"type": "number"}),
                             "shapes": P("array", "图元数组。rect{cx,cy,w,h} / circle{cx,cy,r} / "
                                                  "line{x1,y1,x2,y2} / polyline{points:[[x,y]...],close} / "
                                                  "arc{cx,cy,r,start_deg,end_deg}（逆时针，+X 为 0°）/ "
                                                  "centerline{x1,y1,x2,y2}",
                                         items={"type": "object"}),
                             "end": P("boolean", "画完立即结束草图，默认 false")},
                            ["shapes"])),
            "sw_plane": (self.t_plane,
                         "创建偏移基准面（离某基准面 offset_mm 的新面，负值反向）。"
                         "成功后 sw_sketch 直接传 plane=<返回的 plane 名> 即可在新面上画图。",
                         S({"base_plane": P("string", "基准面，默认 Front Plane"),
                            "offset_mm": P("number", "沿面法向偏移 mm，负值反向")},
                           ["offset_mm"])),
            "sw_extrude": (self.t_extrude,
                           "把当前草图拉伸成实体（若草图还没结束会自动结束）。",
                           S({"depth": P("number", "拉伸深度 mm"),
                              "symmetric": P("boolean", "两侧对称拉伸，默认 false"),
                              "draft_deg": P("number", "拔模角度，默认 0")}, ["depth"])),
            "sw_revolve": (self.t_revolve,
                           "把当前草图旋转成实体（回转体：轴/盘/法兰用这个）。"
                           "草图需含轮廓 + centerline 旋转轴；底层带绕错轴防呆校验，"
                           "产出不像回转体会直接报错而不是静默给错几何。",
                           S({"angle_deg": P("number", "旋转角度，默认 360"),
                              "expect": P("array", "已知期望圆柱参数 [直径_mm, 长度_mm] 时传入做精确校验",
                                          items={"type": "number"})})),
            "sw_cut": (self.t_cut,
                       "用当前草图做切除。草图需画在实体面上（sw_sketch 传 face_point）。",
                       S({"depth": P("number", "切除深度 mm，默认 10"),
                          "through": P("boolean", "完全贯穿，默认 false"),
                          "flip": P("boolean", "反转切除方向。材料在 +Y 侧时必须 true"),
                          "flip_side_to_cut": P("boolean", "切轮廓外侧（与 flip 不同），默认 false")})),
            "sw_hole": (self.t_hole,
                        "打孔（自动在指定基准面建草图 + 切除）。不传 depth 即完全贯穿。",
                        S({"diameter": P("number", "孔径 mm"),
                           "depth": P("number", "孔深 mm；不传=贯穿"),
                           "axis": P("string", "孔轴方向 X/Y/Z，默认 Z"),
                           "cx": P("number", "孔心 x（mm）"), "cy": P("number", "孔心 y（mm）"),
                           "plane": P("string", "基准面，默认 Front Plane")}, ["diameter"])),
            "sw_save": (self.t_save,
                        "保存零件（自动补 .sldprt 后缀）。返回磁盘上的真实大小与 md5，同时列出附带凭据文件。"
                        "verify=true 会关掉再重新打开该文件、重读体积核对 —— 这才是「真的存进去了」的证据。",
                        S({"path": P("string", "保存路径；相对路径会落到输出目录"),
                           "name": P("string", "只给文件名时的名字"),
                           "verify": P("boolean", "保存后重开文件核对体积，默认 false")})),
            "sw_drawing": (self.t_drawing,
                           "从零件生成工程图 .slddrw（标准三视图 + 等轴测，A2@1:2 自适应）。耗时较长。",
                           S({"part": P("string", "零件路径；不传则用当前零件"),
                              "output": P("string", "输出 .slddrw 路径")})),
            "sw_export": (self.t_export,
                          "导出 PDF / DXF / DWG / PNG 视图。",
                          S({"kind": P("string", "pdf / dxf / dwg / image"),
                             "target": P("string", "零件或工程图路径；不传用当前零件"),
                             "output": P("string", "输出路径"),
                             "width": P("number", "image 宽度，默认 1600"),
                             "height": P("number", "image 高度，默认 900")}, ["kind"])),
            "sw_show_window": (self.t_show_window,
                               "把 SolidWorks 主窗口前置并隐藏挡住它的空白首页（界面一片白时用它）。", S({})),
            "sw_screenshot": (self.t_screenshot,
                              "把 SW 窗口前置并截图，用于肉眼验收。"
                              "clean=true 取消选中高亮并归一构图/缩放；"
                              "view 可选 iso/front/top/right/back/bottom/left/current。"
                              "注意：参考几何/草图的隐藏在本机 SW2026 上 API 全部无效"
                              "（BlankRefGeom/BlankSketch/SetUserPreferenceToggle 均无效果），"
                              "要干净的图需手工在「视图 > 隐藏/显示项目」关一次。",
                              S({"path": P("string", "截图 png 路径"),
                                 "clean": P("boolean", "取消选中高亮+归一构图，默认 false"),
                                 "view": P("string", "视角，默认 iso")})),
            "sw_open": (self.t_open,
                        "打开已有零件/装配体并绑定为当前模型。",
                        S({"path": P("string", "文件路径")}, ["path"])),
            "sw_list_docs": (self.t_list_docs, "列出 SW 当前打开的文档。", S({})),
            "sw_close": (self.t_close,
                         "关闭文档；quit=true 时退出 SolidWorks。"
                         "unnamed=true 时批量收掉所有「未命名 零件N/PartN」草稿窗口（保留已保存的成果）。",
                         S({"doc": P("string", "文档标题，不传则关当前"),
                            "unnamed": P("boolean", "清掉所有未命名的测试零件窗口，默认 false"),
                            "quit": P("boolean", "关完退出 SW 进程，默认 false")})),
            "sw_materials": (self.t_materials,
                             "查询本机 SolidWorks 材质库里的真实材质名（写错名字会被拒绝赋值，先查再用）。",
                             S({"query": P("string", "关键字过滤，如 钢 / 铝"),
                                "database": P("string", "材质库名或 .sldmat 路径；不传用主库"),
                                "limit": P("number", "最多返回多少条，默认 60"),
                                "force": P("boolean", "强制重新扫描库")})),
            "sw_helix": (self.t_helix,
                         "画圆并生成螺旋线（可自动先插偏移基准面）。返回 name，"
                         "直接传给 sw_sweep_cut 的 path。单位 mm。"
                         "height 与 turns 二选一，另一个按 pitch 推算。",
                         S({"radius": P("number", "螺旋线半径 mm"),
                            "pitch": P("number", "螺距 mm"),
                            "height": P("number", "轴向高度 mm（与 turns 二选一）"),
                            "turns": P("number", "圈数（与 height 二选一）"),
                            "plane": P("string", "画圆所用基准面，默认 Front Plane"),
                            "offset_mm": P("number", "沿基准面法向偏移，非 0 时自动插偏移基准面"),
                            "cx": P("number", "圆心 x mm"), "cy": P("number", "圆心 y mm"),
                            "reverse": P("boolean", "反向"), "clockwise": P("boolean", "右旋改左旋"),
                            "tapered": P("boolean", "锥形螺旋"),
                            "taper_deg": P("number", "锥角（tapered 时有效）"),
                            "start_angle_deg": P("number", "起始角")},
                           ["radius", "pitch"])),
            "sw_sweep_cut": (self.t_sweep_cut,
                             "画轮廓并沿指定路径特征做扫掠切除（内螺纹/螺旋槽就用它）。"
                             "已内置实测结论：轮廓 mark=1、路径 mark=4，路径按特征名+"
                             "REFERENCECURVES 精确选择，并自动按体积变化判定成败。",
                             S({"path": P("string", "路径特征名（sw_helix 返回的 name）"),
                                "profile": P("array", "轮廓图元，同 sw_sketch 的 shapes 语义",
                                             items={"type": "object"}),
                                "profile_plane": P("string", "轮廓草图基准面，默认 Top Plane"),
                                "reverse": P("boolean", "反向"), "flip": P("boolean", "反侧切除"),
                                "path_types": P("array", "自定义路径类型候选顺序（一般不用传）",
                                                items={"type": "string"})}, ["path"])),
            "sw_measure": (self.t_measure,
                           "测量体积/质量/质心/表面积/包围盒并列出特征名。"
                           "体积与理论值比对是唯一可靠的验收方式，别只看截图。", S({})),
            "sw_edges": (self.t_edges,
                          "列出实体的【边】：索引 i、类型(line/circle/other)、端点、长度、"
                          "圆半径与圆心、两侧相邻面类型。选边/倒角/圆角前先用它拿索引 —— "
                          "不要按坐标猜边（倒角会让孔口边从 z=±1.2 变成 ±0.9113，猜必失败）。"
                          "可直接过滤：type=line 且 faces=[plane,plane] 得到两平面间的棱。",
                          S({"type": P("string", "line / circle / other"),
                             "faces": P("array", "相邻面类型，如 [\"plane\",\"plane\"]"),
                             "min_len": P("number", "最小长度 mm"),
                             "max_len": P("number", "最大长度 mm"),
                             "min_radius": P("number", "圆边最小半径 mm"),
                             "max_radius": P("number", "圆边最大半径 mm"),
                             "filter": P("object", "等价于上面各项的字典写法"),
                             "limit": P("number", "最多返回多少条，默认 40"),
                             "all": P("boolean", "返回全部命中项")})),
            "sw_faces": (self.t_faces,
                         "列出实体的【面】：索引、曲面类型(plane/cylinder/cone/sphere/torus)、"
                         "面积、平面法向。选面做草图或判断孔壁/倒角面时用。",
                         S({"kind": P("string", "只看某一类面，如 plane / cylinder")})),
            "sw_chamfer": (self.t_chamfer,
                           "倒角（角度-距离）。用 edges=[索引] 或 select={过滤} 指定边，"
                           "内部用 IEntity.Select2 按对象精确选中，不靠坐标。"
                           "成功判据是特征数增加【且】体积减小，否则自动回滚。",
                           S({"width": P("number", "倒角距离 mm"),
                              "angle_deg": P("number", "角度，默认 45（仅 mode=angle 时生效）"),
                              "mode": P("string", "equal（等距，默认）/ angle（角度-距离）"),
                              "edges": P("array", "边索引列表，如 [3,4,5,6]"),
                              "select": P("object", "选择器，如 {\"type\":\"line\","
                                                     "\"faces\":[\"plane\",\"plane\"]}")},
                             ["width"])),
            "sw_fillet": (self.t_fillet,
                          "圆角（等半径）。用 edges=[索引] 或 select={过滤} 指定边。"
                          "凸棱去料、凹边加料都合法，因此只校验特征数增加。",
                          S({"radius": P("number", "圆角半径 mm"),
                             "edges": P("array", "边索引列表"),
                             "select": P("object", "选择器，同 sw_chamfer")},
                            ["radius"])),
            "sw_mirror": (self.t_mirror,
                          "镜像特征。features=[特征名]（名字从 sw_measure 的 features 取），"
                          "plane=镜像基准面（Front/Top/Right Plane）。",
                          S({"features": P("array", "要镜像的特征名"),
                             "plane": P("string", "镜像面，默认 Right Plane")},
                            ["features"])),
            "sw_pattern_linear": (self.t_pattern_linear,
                                  "线性阵列。features=[特征名]，direction=线性边索引或 X/Y/Z，"
                                  "count 含原件，spacing_mm 间距。可选第二方向 count2/spacing_mm2。",
                                  S({"features": P("array", "要阵列的特征名"),
                                     "direction": P("string", "线性边索引 或 X/Y/Z"),
                                     "count": P("number", "数量，含原件，默认 2"),
                                     "spacing_mm": P("number", "间距 mm，默认 10"),
                                     "count2": P("number", "第二方向数量，0 表示不用"),
                                     "spacing_mm2": P("number", "第二方向间距 mm")},
                                    ["features", "direction"])),
            "sw_pattern_circular": (self.t_pattern_circular,
                                    "圆阵列。features=[特征名]，axis=圆柱面/圆形边索引或 X/Y/Z，"
                                    "count 含原件，angle_deg 总角度（默认 360）。"
                                    "不传 axis 时自动找实体上第一个圆柱面当轴。",
                                    S({"features": P("array", "要阵列的特征名"),
                                       "axis": P("string", "圆柱面/圆形边索引 或 X/Y/Z"),
                                       "count": P("number", "数量，含原件，默认 4"),
                                       "angle_deg": P("number", "总角度，默认 360"),
                                       "equal_spacing": P("boolean", "均布，默认 true")},
                                      ["features"])),
            "sw_hole_circle": (self.t_hole_circle,
                               "圆周均布孔（法兰孔）。用几何循环实现，不依赖 pattern API —— "
                               "本机 FeatureCircularPattern 恒失败，但法兰圆周孔是最常见的阵列需求。",
                               S({"diameter": P("number", "孔径 mm"),
                                  "bolt_circle_radius": P("number", "孔中心圆半径 mm"),
                                  "count": P("number", "孔数，默认 4"),
                                  "start_angle_deg": P("number", "起始角，默认 0"),
                                  "depth": P("number", "孔深；不传即通孔"),
                                  "axis": P("string", "孔轴 Z/X/Y，默认 Z"),
                                  "plane": P("string", "草图基准面")},
                                 ["diameter", "bolt_circle_radius"])),
            "sw_hole_linear": (self.t_hole_linear,
                               "等间距排孔。几何循环实现，不依赖 pattern API。",
                               S({"diameter": P("number", "孔径 mm"),
                                  "count": P("number", "孔数，含第一个"),
                                  "spacing_mm": P("number", "间距 mm"),
                                  "direction_deg": P("number", "排列方向角，0=+X"),
                                  "start_x": P("number", "首孔 x"),
                                  "start_y": P("number", "首孔 y"),
                                  "depth": P("number", "孔深；不传即通孔"),
                                  "axis": P("string", "孔轴，默认 Z"),
                                  "plane": P("string", "草图基准面")},
                                 ["diameter", "count", "spacing_mm"])),
            "sw_lock": (self.t_lock,
                        "查看或接管 SW 实例锁（命名互斥体）。被「另一个会话占用」卡住时："
                        "status 看 owner_pid 与 server_processes；确认某个残留服务进程"
                        "不在建模后，takeover + force_pid 结束它并接管。",
                        S({"action": P("string", "status（默认）/ takeover"),
                           "force_pid": P("number", "takeover 时指定要结束的残留服务进程 PID"
                                                  "（只接受 sw_mcp_server.py 进程）")})),
            "sw_run_script": (self.t_run_script,
                              "逃生舱：直接执行一个用 import swapi 写的建模脚本（与 调用方的 run 等价）。"
                              "复杂形状在脚本里写比逐条命令更省事。",
                              S({"path": P("string", "脚本路径"),
                                 "args": P("array", "传给脚本的额外参数", items={"type": "string"}),
                                 "timeout_s": P("number", "超时秒数，默认 900")}, ["path"])),
            "sw_cleanup": (self.t_cleanup,
                           "大扫除：删除失败操作留下的孤儿草图、隐藏自建的偏移基准面。"
                           "被特征消费过的草图绝不会删。先 dry_run=true 预览清单再执行。",
                           S({"dry_run": P("boolean", "只预览不执行，默认 false")})),
        }

    def tool_specs(self):
        """按【建模流程顺序】输出工具清单，而不是字典插入顺序。

        调用方（LLM）是顺序读这份列表的，顺序本身就在传递"该按什么次序
        用"。排序比再加一个"指南"工具有效，也不占工具名额。
        """
        table = self.tools()
        order = {n: i for i, n in enumerate(_GROUP_ORDER)}
        names = sorted(table, key=lambda n: (order.get(n, 999), n))
        out = []
        for name in names:
            fn, desc, schema = table[name]
            ann = {"title": _TITLES.get(name, name)}
            if name in _READONLY:
                # 只读 + 幂等，客户端可以据此跳过确认、允许并行重试
                ann["readOnlyHint"] = True
                ann["idempotentHint"] = True
                ann["openWorldHint"] = False
            if name in _DESTRUCTIVE:
                # 会关窗口/丢未保存内容，客户端可以据此加警示
                ann["destructiveHint"] = True
            out.append({"name": name, "description": desc,
                        "inputSchema": schema, "annotations": ann})
        return out

    def _fail(self, code, message, hint="", extra=None):
        """统一的失败返回：错误码 + 人话 + 可执行下一步 + 当前模型状态。

        不再回吐 traceback —— 它对调用方毫无用处，只会把真正的原因埋掉。
        完整栈仍然记在 stderr 日志里，排查时看日志。
        """
        body = {"ok": False, "code": code, "error": message}
        if hint:
            body["hint"] = hint
        if extra:
            body.update(extra)
        try:
            body["state"] = self._snapshot()
        except Exception:
            pass
        return {"content": [{"type": "text",
                             "text": json.dumps(body, ensure_ascii=False,
                                                indent=2, default=_json_safe)}],
                "isError": True}

    def call_tool(self, name: str, args: dict) -> dict:
        table = self.tools()
        if name not in table:
            near = difflib.get_close_matches(name, list(table), n=2, cutoff=0.5)
            return self._fail("UNKNOWN_TOOL", "没有这个工具: %s" % name,
                              ("是否想用 %s？" % " / ".join(near)) if near
                              else "可用工具: " + ", ".join(sorted(table)))
        fn, _desc, schema = table[name]
        _log("call %s %s" % (name, json.dumps(args, ensure_ascii=False)[:300]))
        t0 = time.time()

        # ① 参数纠错：把 "10"→10、edges=3→[3] 这类高频误用就地修好并告知
        args, notes = _coerce_args(schema, args or {})
        # ② 参数校验：必填/类型/越界，拦在进 COM 之前，报错精确到字段
        problems = _check_args(schema, args)
        hard = [p for p in problems if p[0] == "error"]
        soft = [p for p in problems if p[0] == "warning"]
        if hard:
            _log("BAD_ARGS %s: %s" % (name, hard))
            return self._fail(
                "BAD_ARGS", "参数不合法：" + "；".join(p[2] for p in hard),
                "按上面的字段提示改正后重试；本工具 schema 见 tools/list",
                {"fields": [{"field": p[1], "problem": p[2]} for p in hard]})
        notes = notes + [p[2] for p in soft]

        try:
            res = fn(args)
        except Exception as e:
            info = _diagnose(e)
            _log("FAIL %s: %r\n%s" % (name, e, traceback.format_exc()))
            return self._fail(info["code"], str(e) or type(e).__name__,
                              info["hint"],
                              {"retryable": info["retryable"],
                               "rolled_back": info["rolled_back"],
                               "warnings": notes or None})

        _log("done %s in %.1fs" % (name, time.time() - t0))
        if isinstance(res, dict) and res.get("ok") is False:
            # 内部判定失败却被包成正常返回，会让调用方以为成功了
            return self._fail(res.get("code") or "OP_FAILED",
                              res.get("error") or res.get("reason") or "操作未成功",
                              res.get("hint") or "", {"detail": res})
        if not isinstance(res, dict):
            return _ok(res)

        # ③ 成功信封：brief（干了什么）/ state（现在什么状态）/ next（下一步）
        out = dict(res)
        out.setdefault("ok", True)
        out["op"] = name
        try:
            st = self._snapshot(volume=out.get("volume_mm3"))
            # 顶层也放一份体积：调用方最常要看的就是它，不该逼着去 state 里挖
            if out.get("volume_mm3") is None and st.get("volume_mm3") is not None:
                out["volume_mm3"] = st["volume_mm3"]
            out["brief"] = self._brief(name, args, out, st)
            out["state"] = st
            nx = self._next_steps(name, args, out, st)
            if nx:
                out["next"] = nx
        except Exception as e:
            _log("envelope failed: %r" % (e,))
        out["elapsed_s"] = round(time.time() - t0, 2)
        if notes:
            out["warnings"] = notes
        return _ok(out)


# ══ ⑤ JSON-RPC 主循环 ══════════════════════════════════════════════════════
def _handle(server: "SolidWorksServer", msg: dict):
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        client_ver = params.get("protocolVersion") or PROTOCOL_VERSION
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": client_ver if client_ver else PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            # MCP 规范里 server 给 client 的正式"使用须知"通道。
            # 这些约定都是本项目实测踩出来的，写在这里比每次靠试错便宜得多。
            "instructions": (
                "SolidWorks 零件建模服务。单位一律 mm（内部已转米，不要自己 /1000）。\n\n"
                "【标准流程】\n"
                "sw_status → sw_launch → sw_new_part → sw_sketch → sw_extrude / sw_cut\n"
                "→ 细节（sw_edges → sw_chamfer / sw_fillet）→ sw_measure → sw_save(verify=true)\n\n"
                "【每个返回都自带三样东西，照着看就行】\n"
                "· brief  一句话结果，含体积变化\n"
                "· state  当前模型：doc / features / volume_mm3 / sketch_open\n"
                "· next   建议的下一步调用（带真实参数值，如螺旋线名、边索引）\n"
                "失败返回 ok=false + code + hint + rolled_back。"
                "rolled_back=true 表示该步已自动回滚、模型停在操作前，改参数重试即可。\n\n"
                "【验收只看数字】\n"
                "体积用 sw_measure 与理论值比对；截图只作外观参考。"
                "特征数没增加或体积没变就是静默失败（工具会自动撤销）。\n\n"
                "【必须遵守的实测结论】\n"
                "1) 选边选面先 sw_edges / sw_faces 拿索引，不要按坐标猜"
                "（倒角会让孔口边从 z=±1.2 变成 ±0.9113）。"
                "倒角/圆角会改变全部边索引，再选边前必须重新列举。\n"
                "2) 内螺纹用 sw_helix + sw_sweep_cut（轮廓 mark=1、路径 mark=4，"
                "工具已封装）；原生「螺纹」特征在本机 CreateFeature(87) 恒返回 None。\n"
                "3) 特征级阵列/镜像的原生 API 在本机全部返回 None。"
                "sw_mirror / sw_pattern_* / sw_hole_circle / sw_hole_linear "
                "内部已换成几何循环实现，直接用这些工具，不要手写 FeatureLinearPattern。\n"
                "4) 报 SW_BUSY 时用 sw_lock(action='status') 查 owner_pid，已死则 takeover。\n"
                "5) 参考几何/草图的隐藏在本机 SW2026 的 API 全部无效，"
                "要干净截图需手工在「视图 > 隐藏/显示项目」关一次。\n"
                "6) 传参尽量给数字（depth=5），不要给带单位的字符串（\"5mm\"）。"
                "常见误用会被自动纠正并在 warnings 里回显。"
            )}}

    if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": server.tool_specs()}}

    if method == "tools/call":
        name = params.get("name") or ""
        args = params.get("arguments") or {}
        result = server.call_tool(name, args)
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": "Method not found: %s" % method}}


def main():
    _log("start | tools=%s | state=%s" % (TOOLS_DIR, STATE_DIR))
    server = SolidWorksServer()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as e:
            _log("bad json: %r" % (e,))
            continue
        try:
            resp = _handle(server, msg)
        except Exception as e:
            _log("handler crashed: %r\n%s" % (e, traceback.format_exc()))
            if msg.get("id") is not None:
                resp = {"jsonrpc": "2.0", "id": msg.get("id"),
                        "error": {"code": -32603, "message": str(e)}}
            else:
                resp = None
        if resp is not None:
            _send(resp)
    _log("stdin closed, exit")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
