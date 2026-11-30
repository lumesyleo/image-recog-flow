"""批量图片 AI 识别 —— velluwork-kit 版（v2）

界面走 velluwork-kit 的「宿主出 JSON、浏览器照着画」；业务逻辑保持独立：

    布局      左侧纵向导航，右侧是当前导航项的内容
    工作台    作业控制条（开始 / 停止 / 强制停止）+ 进度 + 日志 + 结果 + 环境自检
    配置      目录 / 接口 / 图像 / 提示词 / 合并 各占一个导航项，改一次长期用
    接口      OpenAI 兼容 / Anthropic / Gemini 三档，本地服务或远程 API 都能用
    清单      拉取接口上的模型，改名、备注、排序、选用；同一接口下可存多套方案
    运行      任务在服务端线程里跑；刷新页面、关标签页、换台机器看，进度都一样
    停止      取消 = 做完这张就停（保住产物）；强制停止 = 注入异常，立刻断开请求
    过程      统计格 + 两条进度 + 日志 + 逐图台账
    结果      每张图一张卡，点开就是那个 .md 文件
    环境      接口连不连得上、API Key 对不对、目录可不可写
    顺带      把结果合并成单文件

启动：python app.py            （默认 8280）
      python app.py --port 8300 --no-browser
"""

from __future__ import annotations

import base64
import html
import io
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps

import velluwork as kit
from velluwork import envcheck, files, llm, models as modelkit, net
from velluwork.envcheck import FAIL, OK, WARN

APP_VERSION = "0.4.0"
ROOT = Path(__file__).resolve().parent

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
TEXT_EXTS = (".md", ".txt")
SORTS = {"name": "名称", "mtime": "修改日期", "ctime": "创建日期", "shoot_date": "拍摄日期"}

# 系统提示词里这个标记会被「主题引导」替换；留空则整节消失
THEME_PLACEHOLDER = "{{THEME_GUIDE}}"

DEFAULT_SYSTEM_PROMPT = """请仔细分析这张图片，并严格按照以下要求输出结构化结果：

{{THEME_GUIDE}}

1. 【主体判断与文字识别 (OCR)】：
   - 首先判断图片中的文字是否为“核心主体”。
   - 如果文字是核心信息（如：文档、截图、海报、路牌、商品包装说明、聊天记录等），请进行高精度 OCR，完整提取并保持原有结构（表格请用 Markdown 表格还原）。
   - 如果文字仅仅是装饰、背景或附属物（例如：书架上密密麻麻的书脊、背景里的模糊招牌、衣服上的印花、风景中的文字等），请停止 OCR，将其视为图像视觉元素的一部分。

2. 【视觉分析】：
   - 对于非文字为主的区域，或上述判定为“非主体文字”的区域，请进行简要的解释和分析，说明其核心内容、构图、色彩或含义。

3. 【全覆盖要求】：
   - 请确保照片中所有的核心元素都被处理到（纯装饰性背景或无意义的噪点除外）。

4. 【禁止编造】：
   - 任何无法从图片中直接确认的信息，请明确写为“图片中未体现”，严禁臆测或编造。

请以 Markdown 格式输出，使用清晰的标题区分不同区域的分析。
直接输出分析结果本身，不要写开场白、结束语或重复以上要求的说明。"""

THEME_PRESETS = {
    "旅行 / 游记": "这批图片来自同一次出行，请重点关注时间线、地点线索、人物与事件的关系，"
                  "并按拍摄顺序组织内容；能推断出的地点请注明推断依据。",
    "票据 / 证件": "这批图片是需要留档的票据与证件，请优先保证字段完整、金额与日期零误差，"
                  "不确定的字符用【存疑】标出，不要自行补全。",
    "商品 / 素材": "这批图片将用于商品库与素材库建设，请重点描述品类、材质、颜色、款式细节与"
                  "可辨识的品牌信息，并给出可用的检索关键词。",
    "教学 / 讲义": "这批图片用于制作教学讲义，请把图中的关键步骤、标注、公式与示意图结构讲清楚，"
                  "必要时补充简短说明，但不要扩展图片中没有的内容。",
    "纯客观记录": "请只做客观、白描式的记录，不做任何推测性解读；"
                  "无法确认的信息一律写“图片中未体现”。",
}

DEFAULT_SETTINGS = {
    # 目录与输出
    "input_dir": "",
    "output_dir": "",
    "sort_by": "name",
    "out_format": "md",
    "overwrite": False,
    # 接口与模型：provider 决定 payload/鉴权/响应怎么解析，细节在 velluwork.llm
    "provider": "openai",
    "api_url": "http://127.0.0.1:8186/v1/chat/completions",
    "api_key": "",
    "model_name": "Qwen3VL-8B",
    "timeout_seconds": 120,
    "max_retries": 3,
    "max_image_dimension": 1920,
    "jpeg_quality": 85,
    # 提示词
    "theme_guide": "",
    "system_prompt": DEFAULT_SYSTEM_PROMPT,
    # 合并
    "merge_name": "合并-{timestamp}.md",
    "merge_sort": "name",
    "merge_title": 2,
    "merge_sep": True,
    # 界面端口（沿用 v1 的 8280，书签不用改）
    "port": 8280,
}

BOUNDS = {
    "timeout_seconds": (10, 3600),
    "max_retries": (1, 10),
    "max_image_dimension": (512, 8000),
    "jpeg_quality": (50, 95),
    "merge_title": (1, 6),
    "port": (1024, 65535),
}

# ============================================================ 纯函数（不碰界面）

def scan_images(folder: Path) -> list[Path]:
    """目录里的图片，不递归——和 v1 一致，避免误把素材库子目录一起卷进来。"""
    return [p for p in files.scan(folder, IMAGE_EXTS, recursive=False)
            if not p.name.startswith(".")]


def creation_time(p: Path) -> float:
    st = p.stat()
    if sys.platform == "win32":
        return st.st_ctime
    return getattr(st, "st_birthtime", st.st_mtime)


def shoot_time(p: Path) -> float:
    """EXIF 拍摄时间；没有就返回 0，排序时退回修改时间。"""
    try:
        with Image.open(p) as im:
            exif = im.getexif()
            raw = exif.get(36867) or exif.get(306)          # DateTimeOriginal / DateTime
            if raw:
                return datetime.strptime(str(raw).strip(), "%Y:%m:%d %H:%M:%S").timestamp()
    except Exception:
        pass
    return 0.0


def order(images: list[Path], how: str) -> list[Path]:
    if how == "mtime":
        return sorted(images, key=lambda p: p.stat().st_mtime)
    if how == "ctime":
        return sorted(images, key=creation_time)
    if how == "shoot_date":
        return sorted(images, key=lambda p: shoot_time(p) or p.stat().st_mtime)
    return sorted(images, key=lambda p: p.name.lower())


def encode_image(path: Path, max_dim: int, quality: int) -> str:
    """缩放 + 转 JPEG + base64。顺手抹掉 EXIF 方向：手机竖拍的照片不会被转 90°。"""
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        if max(im.size) > max_dim:
            im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def build_prompt(base: str, guide: str) -> str:
    """把主题引导注入系统提示词。

    - 有引导：在占位符处插入一段独立区块；自定义提示词里没占位符就插到最前面。
    - 无引导：占位符所在整行删掉，不留「未提供线索」这类废话。
    """
    base = (base or "").strip()
    guide = (guide or "").strip()

    if not guide:
        if THEME_PLACEHOLDER not in base:
            return base
        kept = []
        for line in base.splitlines():
            if THEME_PLACEHOLDER not in line:
                kept.append(line)
                continue
            rest = line.replace(THEME_PLACEHOLDER, "")
            if rest.strip():
                kept.append(rest)
        return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    block = (
        "【本次任务背景与额外线索】\n"
        "（以下内容由使用者提供，用于帮助你理解这批图片的选取背景与分析方向；"
        "请仅将其作为理解依据，不要在输出中复述这段说明。）\n"
        f"{guide}"
    )
    if THEME_PLACEHOLDER in base:
        return base.replace(THEME_PLACEHOLDER, block)
    return f"{block}\n\n{base}"


def stats_row(total: int, ok: int, fail: int, skip: int, t0: float) -> list[dict]:
    return [
        {"label": "总数", "value": str(total)},
        {"label": "成功", "value": str(ok), "tone": "ok"},
        {"label": "跳过", "value": str(skip)},
        {"label": "失败", "value": str(fail), "tone": "fail" if fail else ""},
        {"label": "用时", "value": files.human_time(time.time() - t0)},
    ]


# ============================================================ Studio 与面板

st = kit.Studio(
    name="批量图片 AI 识别",
    subtitle="本地批量识图 · OCR + 视觉分析 · 支持主题引导",
    icon="bi-images",
    version=APP_VERSION,
    root=ROOT,
    settings=DEFAULT_SETTINGS,
    bounds=BOUNDS,
    # 首次运行按仓库里的模板生成 app_settings.json；模板入库、本机那份被 .gitignore 忽略
    settings_template="app_settings.example.json",
    # 顶栏的全局保存：设置拆到好几个导航页以后，「保存」不能只长在一页上。
    # 每页再各自带一颗「保存设置」（各表单 save=True 生成），存哪页算哪页。
    global_save=True,
    # 导航：左侧那一列入口，右侧是当前入口的内容。
    # 一类卡片一页、每页一列——分栏会把卡片挤成窄条，不如按类别拆开清爽。
    pages=[
        {"id": "home", "label": "工作台", "icon": "bi-speedometer2", "group": "工作"},
        {"id": "out", "label": "识别结果", "icon": "bi-file-earmark-text", "group": "工作"},
        {"id": "env", "label": "环境自检", "icon": "bi-clipboard2-check", "group": "工作"},
        {"id": "dirs", "label": "目录与输出", "icon": "bi-folder2-open", "group": "配置"},
        {"id": "api", "label": "模型接口", "icon": "bi-plug", "group": "配置"},
        {"id": "models", "label": "模型清单", "icon": "bi-list-ul", "group": "配置"},
        {"id": "image", "label": "图像设置", "icon": "bi-image", "group": "配置"},
        {"id": "prompt", "label": "提示词", "icon": "bi-chat-left-text", "group": "配置"},
        {"id": "merge", "label": "合并输出", "icon": "bi-intersect", "group": "配置"},
        # 先占个位：设置项已经按分类拆到上面了，这一项以后再启用
        {"id": "advanced", "label": "高级设置", "icon": "bi-sliders", "group": "其他",
         "disabled": True,
         "empty": "设置项已经按分类拆到上面的导航里，这一项先留着不用；以后放只放不常用的高级开关。"},
    ],
)
s = st.settings
s.seed_from(ROOT / "config.json")          # 第一次运行：把 v1 的 config.json 抄过来

# 作业控制条：开始 / 停止 / 强制停止，都放在工作台顶部。
# 开始要跨面板取值（目录、接口、图像、提示词分属不同导航项），所以写 from。
st.jobbar(
    start={"id": "recognize", "label": "开始识别", "icon": "bi-play-fill",
           "from": ["cfg", "model", "image", "prompt"]},
    page="home",
    hint="任务在服务端跑：刷新页面、关标签页都不影响，重新打开还能接上进度。",
)

notice = st.notice(
    "notice", title="模型服务没连上", tone="warn", icon="bi-plug", col="full-top",
    page="home",
    text="接口探不通。核对接口地址和 API Key，或确认模型服务已经启动。",
    visible=False,
    actions=[
        {"id": "checks:refresh", "label": "重新检测", "icon": "bi-arrow-clockwise", "style": "ghost sm"},
    ],
)


def dir_state(raw, must_exist: bool = True) -> tuple[str, str]:
    raw = str(raw or "").strip()
    if not raw:
        return WARN, "还没设置"
    p = Path(raw)
    if p.is_dir():
        probe = p / ".studio_write_probe"
        try:
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            return FAIL, f"不可写：{exc}"
        n = len(scan_images(p))
        return OK, f"{p} · " + (f"{n} 张图片" if n else "暂时没有图片")
    if not must_exist:
        parent = p.parent
        if parent.is_dir():
            return WARN, "还不存在，开始时会创建"
        return FAIL, f"父目录也不存在：{parent}"
    return FAIL, f"目录不存在：{p}"


def check_api() -> tuple[str, str]:
    """按 provider 探活并列模型。4xx 也算通（net.probe 的约定），区分「服务没起」和「鉴权没过」。"""
    key = str(s.get("provider") or "openai")
    url = str(s.get("api_url") or "").strip()
    if not url:
        return FAIL, "接口地址是空的"
    try:
        names, detail = llm.models(key, url, api_key=str(s.get("api_key") or ""), timeout=3)
    except ValueError as exc:
        return FAIL, str(exc)
    if names:
        return OK, f"{detail} · {len(names)} 个模型：" + "、".join(names[:2])
    # 探得通但列不出模型也算通：有些兼容端点不提供 /models
    return OK, f"{detail} · 未列出模型（不影响调用）"


checks = st.checks(title="环境自检", col="main", page="env")
checks.add("python", "Python 解释器", envcheck.check_python)
checks.add("pillow", "Pillow", lambda: envcheck.check_package("Pillow"))
checks.add("api", "模型接口", check_api, action="checks:refresh", action_label="重新检测")
checks.add("indir", "输入目录", lambda: dir_state(s.get("input_dir")))
checks.add("outdir", "输出目录", lambda: dir_state(s.get("output_dir"), must_exist=False))

# ---- 目录与输出 ----
cfg = st.form(
    "cfg", title="目录与输出", col="main", page="dirs",
    hint="改完点本页的「保存设置」存下来；直接点「开始识别」也行——界面上的值会先并进配置再开跑。",
    save=True,
    fields=[
        {"key": "input_dir", "label": "输入目录", "value": s.get("input_dir"),
         "placeholder": r"D:\Images", "pick": "folder"},
        {"key": "output_dir", "label": "输出目录", "value": s.get("output_dir"),
         "placeholder": r"D:\Output", "pick": "folder",
         "hint": "每张图一个同名 .md；不覆盖时已存在的会跳过"},
        {"type": "select", "key": "sort_by", "label": "处理顺序",
         "value": s.get("sort_by"),
         "options": [{"label": v, "value": k} for k, v in SORTS.items()]},
        {"type": "select", "key": "out_format", "label": "输出格式", "value": s.get("out_format"),
         "options": [{"label": "Markdown (.md)", "value": "md"},
                     {"label": "纯文本 (.txt)", "value": "txt"}]},
        {"type": "bool", "key": "overwrite", "label": "覆盖已存在的输出", "value": bool(s.get("overwrite"))},
    ],
    buttons=[
        {"id": "config:open_out", "label": "打开输出目录", "icon": "bi-folder2-open", "style": "ghost sm"},
    ],
)

# ---- 模型接口：只管怎么连，用哪个模型在下面的清单里选 ----
model = st.form(
    "model", title="模型接口", col="main", page="api",
    hint="三家格式都支持。服务要自己先起好，这里只填接口地址；远程 API 直接用官方地址。",
    save=True,
    fields=[
        {"type": "select", "key": "provider", "label": "接口格式",
         "value": str(s.get("provider") or "openai"), "options": llm.choices(),
         "hint": "OpenAI 兼容端点（本地 llama.cpp / Ollama / LM Studio，远程各家）都选第一项"},
        {"key": "api_url", "label": "接口地址", "value": s.get("api_url"),
         "placeholder": "http://127.0.0.1:8186/v1/chat/completions",
         "hint": "写到 /v1 也行，程序会自己补 /chat/completions"},
        {"type": "password", "key": "api_key", "label": "API Key", "value": s.get("api_key"),
         "placeholder": "远程服务必填；本地服务留空", "optional": True,
         "hint": "只遮显示，明文写在本机 app_settings.json（已 gitignore）"},
        {"type": "number", "key": "timeout_seconds", "label": "单张超时（秒）",
         "value": s.get("timeout_seconds"), "min": 10, "max": 3600, "step": 10},
        {"type": "number", "key": "max_retries", "label": "最多尝试次数",
         "value": s.get("max_retries"), "min": 1, "max": 10, "hint": "含首次；本机模型正常时 1 次就够"},
    ],
    buttons=[
        {"id": "api:test", "label": "测试连接", "icon": "bi-plug", "style": "outline sm"},
        {"id": "api:preset", "label": "套用默认地址", "icon": "bi-magic", "style": "ghost sm"},
    ],
)

# ---- 图像设置 ----
image = st.form(
    "image", title="图像设置", col="main", page="image",
    hint="送进模型之前先缩一遍。越大越清晰也越慢；1920 一般够 OCR。",
    save=True,
    fields=[
        {"type": "number", "key": "max_image_dimension", "label": "图片最大边长（px）",
         "value": s.get("max_image_dimension"), "min": 512, "max": 8000, "step": 128},
        {"type": "number", "key": "jpeg_quality", "label": "JPEG 质量",
         "value": s.get("jpeg_quality"), "min": 50, "max": 95, "step": 5},
    ],
)

# ---- 模型清单：探到的 + 手填的，选一个用，试跑一次看答复 ----
# 清单是本机派生数据，换成 model_catalog.json 单独存，不混进 app_settings.json。
CATALOG_FILE = ROOT / "model_catalog.json"
catalog = modelkit.Catalog().load(CATALOG_FILE)

MODEL_ACTS = [
    {"id": "model:use", "label": "选用", "style": "outline sm", "icon": "bi-check2"},
    {"id": "model:up", "label": "上移", "style": "ghost sm", "icon": "bi-arrow-up",
     "icon_only": True, "params": {"delta": -1}},
    {"id": "model:down", "label": "下移", "style": "ghost sm", "icon": "bi-arrow-down",
     "icon_only": True, "params": {"delta": 1}},
    {"id": "model:probe", "label": "试跑", "style": "ghost sm", "icon": "bi-play",
     "icon_only": True},
    {"id": "model:edit", "label": "改名/备注", "style": "ghost sm", "icon": "bi-pencil",
     "icon_only": True},
    {"id": "model:remove", "label": "删除", "style": "ghost sm", "icon": "bi-trash",
     "icon_only": True},
]

SCHEME_ACTS = [
    {"id": "scheme:load", "label": "载入", "style": "outline sm", "icon": "bi-folder2-open"},
    {"id": "scheme:delete", "label": "删除", "style": "ghost sm", "icon": "bi-trash",
     "icon_only": True},
]


def _model_states() -> dict[str, str]:
    """查服务上各模型当前是什么状态。查不到就当没这回事——不能为了显示状态把界面卡住。

    llama.cpp 的 router 模式（--models-preset）同一时刻通常只留一个模型，
    换个模型要把上一个卸载掉、新的加载进来（几秒到几十秒）。用户看到
    「未加载」才不会以为出了故障。
    """
    url = str(s.get("api_url") or "").strip()
    if not url:
        return {}
    try:
        data = net.get_json(llm.models_url("openai", url), timeout=1.5)
    except Exception:  # noqa: BLE001
        return {}
    if not data:
        return {}
    out: dict[str, str] = {}
    for m in (data.get("data") or []):
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "")
        st = m.get("status")
        if mid and isinstance(st, dict) and st.get("value"):
            out[mid] = str(st["value"])
    return out


def refresh_catalog() -> None:
    """把清单和方案画出来。不碰补录表单——用户可能正在那儿打字。"""
    states = _model_states()
    items = catalog.items(actions=MODEL_ACTS)
    for row in items:
        mid = str((row.get("params") or {}).get("id") or "")
        state = states.get(mid, "")
        if state == "loaded":
            row["detail"] += " · 已加载"
        elif state == "loading":
            row["detail"] += " · 加载中"
        elif state == "unloaded":
            row["detail"] += " · 未加载（用到时会自动加载）"
    cur = catalog.current()
    note = f"{len(catalog.entries)} 个 · 当前 {cur or '未选'}"
    if states and states.get(cur) == "unloaded":
        note += " · 当前模型还没加载，第一次请求会自动加载它"
    model_panel.set_items(items, note=note)
    scheme_panel.set_items(
        [{"label": n, "detail": f"{len(sc.entries)} 个 · 当前 {sc.selected or '未选'}",
          "actions": SCHEME_ACTS, "params": {"name": n}}
         for n, sc in sorted(catalog.schemes.items())],
        note=f"{len(catalog.schemes)} 套",
    )
    # 方案下拉不在这儿动：动作里改完方案会重建选项，普通刷新别把用户选的那项冲掉
    # 清单变了，折叠行摘要也跟着变
    model.summary = _model_line()
    model.bump()


model_panel = st.list(
    "models", title="模型清单", col="main", page="models",
    empty="还没模型。点「测试连接」自动拉取，或在下面手工补一个。",
    hint="接口列模型就自动拉进来；列不全的手填补上。改名和备注只给人看，请求里发的还是 id。",
    actions=[
        {"id": "models:detect", "label": "从接口拉取", "icon": "bi-arrow-repeat", "style": "outline sm"},
        {"id": "models:sort", "label": "按名称排序", "icon": "bi-sort-alpha-down", "style": "ghost sm"},
    ],
)

model_edit = st.form(
    "model_edit", title="补录 / 改名", col="main", page="models",
    hint="填模型 id 加一条；已有 id 则改它的显示名和备注。备注可以记 mmproj 配对。",
    fields=[
        {"key": "model_id", "label": "模型 id（请求里发的名字）",
         "placeholder": "例如 qwen3vl:8b"},
        {"key": "name", "label": "显示名（选填）", "placeholder": "例如 主力识图"},
        {"key": "note", "label": "备注（选填）",
         "placeholder": "例如 mmproj=mmproj-F16.gguf"},
    ],
    buttons=[
        {"id": "model:save", "label": "保存", "icon": "bi-check2", "style": "outline sm"},
    ],
)

scheme_panel = st.list(
    "schemes", title="模型方案", col="main", page="models",
    empty="还没方案。把当前清单存成一套，以后一键切回来。",
    hint="同一接口下存几组不同模型。方案只记清单和选中项，不动接口地址。",
)

scheme_edit = st.form(
    "scheme_edit", title="保存方案", col="main", page="models",
    hint="起个名字存当前清单。名字不能重复；「重命名」把左边选中的方案改成新名字。",
    fields=[
        {"key": "scheme_name", "label": "方案名", "placeholder": "例如 识图组 / 纯文本组"},
        {"type": "select", "key": "scheme_pick", "label": "已有方案", "value": "",
         "options": [{"label": "（未选）", "value": ""}]},
    ],
    buttons=[
        {"id": "scheme:save", "label": "保存当前清单", "icon": "bi-plus-lg", "style": "outline sm"},
        {"id": "scheme:rename", "label": "重命名", "icon": "bi-pencil", "style": "ghost sm"},
    ],
)

probe_view = st.html("probe", title="试跑结果", col="main", page="models")
probe_view.visible = False

# ---- 提示词 / 主题引导 ----
prompt = st.form(
    "prompt", title="提示词 / 主题引导", col="main", page="prompt",
    save=True,
    fields=[
        {"type": "textarea", "key": "theme_guide", "label": "主题引导（选填）",
         "value": s.get("theme_guide"),
         "placeholder": "例如：这批图片来自同一次云南旅行，请按拍摄顺序整理成游记；"
                       "地点不确定时不要猜，只写“图片中未体现”。",
         "hint": "图片本身给不了的背景/方向。留空则只按图片内容解析"},
        {"type": "select", "key": "preset", "label": "快捷预设", "value": "",
         "options": [{"label": "（不套用）", "value": ""}]
                    + [{"label": k, "value": k} for k in THEME_PRESETS]},
        {"type": "textarea", "key": "system_prompt", "label": "系统提示词",
         "value": s.get("system_prompt"),
         "hint": f"{THEME_PLACEHOLDER} 是主题引导的插入位置，留空时整节消失"},
    ],
    buttons=[
        {"id": "prompt:apply", "label": "套用预设", "icon": "bi-magic", "style": "outline sm"},
        {"id": "prompt:preview", "label": "预览最终提示词", "icon": "bi-eye", "style": "ghost sm"},
        {"id": "prompt:reset", "label": "恢复默认", "icon": "bi-arrow-counterclockwise", "style": "ghost sm"},
    ],
)

# ---- 工作台：进度与过程（开始 / 停止 / 强制停止在顶部的作业控制条上） ----
prog = st.progress("progress", title="运行进度", col="main", page="home",
                   overall_label="总进度", current_label="当前图片")
ledger = st.list("files", title="本批文件", col="main", page="home", empty="开始后，这里逐张出现处理结果")
results = st.results("results", title="识别结果", col="main", page="out", empty="尚无结果")
preview = st.html("preview", title="最终提示词", col="main", page="prompt")
preview.visible = False
preview.bump()

# ---- 合并成单文件 ----
merge = st.form(
    "merge", title="合并成单文件", col="main", page="merge",
    hint="把输出目录里的 .md/.txt 按顺序拼成一份，用于游记、讲义这类要通读的场景。",
    save=True,
    fields=[
        {"key": "merge_name", "label": "输出文件名", "value": s.get("merge_name"),
         "hint": "{timestamp} 会换成 20261129_143000 这样的时间"},
        {"type": "select", "key": "merge_sort", "label": "顺序", "value": s.get("merge_sort"),
         "options": [{"label": "名称", "value": "name"},
                     {"label": "修改日期", "value": "mtime"},
                     {"label": "创建日期", "value": "ctime"}]},
        {"type": "number", "key": "merge_title", "label": "标题级别", "value": s.get("merge_title"),
         "min": 1, "max": 6, "hint": "2 = 每个文件一个 ## 标题"},
        {"type": "bool", "key": "merge_sep", "label": "文件之间加 --- 分隔",
         "value": bool(s.get("merge_sep"))},
    ],
    submit={"id": "merge", "label": "合并输出目录", "kind": "job", "icon": "bi-intersect",
            "from": ["cfg", "merge"]},
)

# ---- 折叠：设置项拆成独立导航项后就不用再靠折叠腾地方了 ----
# 只剩「环境自检」还折着——它是工作台左栏那张小卡片，展开与否不影响别的。
# 折叠状态由浏览器记着（按面板 id），所以这里给的 collapsed 只是首次的默认值。
# 自检里一旦有 fail，前端会自己展开——折叠着报红等于没报。


def _model_line() -> str:
    """折叠后那一行摘要：格式 · 模型名 · 接口主机。比整条 URL 好读得多。"""
    name = Path(str(s.get("model_name") or "")).stem or "未选模型"
    url = str(s.get("api_url") or "")
    host = url.split("//")[-1].split("/")[0] if url else "未填地址"
    label = llm.defaults(s.get("provider"))["label"]
    return f"{label} · {name} · {host}"


def _prompt_line() -> str:
    guide = str(s.get("theme_guide") or "").strip()
    if not guide:
        return "默认提示词 · 无主题引导"
    return f"默认提示词 · 主题引导 {len(guide)} 字"


checks.collapsible(collapsed=True)


@st.on_save
def _after_save(changed: list[str], scope: str):
    """设置存下去之后要补两件事。

    - 摘要行跟着配置走，否则保存完还挂着旧的模型名；
    - 输出目录重新放行——换了目录以后，结果卡片的下载链接才打得开。
    """
    st.paths.allow(s.get("output_dir"))
    model.summary = _model_line()
    prompt.summary = _prompt_line()
    return None


# 清单和配置互相补齐：首次运行把配置里的模型名收进清单；
# 之后以清单里的 current 为准（上次手填的 id 可能被删了）。
if not catalog.entries:
    catalog.add(str(s.get("model_name") or ""), source=modelkit.MANUAL)
    catalog.save(CATALOG_FILE)
if catalog.current() and catalog.current() != s.get("model_name"):
    s.set(model_name=catalog.current())
    s.save()
# 方案下拉跟着磁盘里的清单走
scheme_edit.set_fields([
    {"key": "scheme_name", "label": "方案名", "placeholder": "例如 识图组 / 纯文本组"},
    {"type": "select", "key": "scheme_pick", "label": "已有方案", "value": "",
     "options": [{"label": "（未选）", "value": ""}] + catalog.scheme_options()},
])
refresh_catalog()

# ============================================================ 动作

def refresh_checks() -> list:
    items = checks.refresh()
    api_item = checks.get("api")
    if api_item is not None and api_item.status == FAIL:
        st.view.badge("api", "模型未连接", "fail", "bi-plug")
        # 横幅说人话，原始报错留在自检那一行里
        notice.show(
            "模型接口没连上",
            f"{api_item.detail}。核对接口地址和 API Key，或确认模型服务已经启动。",
            tone="warn",
        )
    else:
        st.view.badge("api", f"就绪 · {s.get('model_name')}", "ok", "bi-cpu")
        notice.hide()
    return items


def act_open_out(params: dict) -> dict:
    raw = str(s.get("output_dir") or "").strip()
    if not raw:
        return {"error": "还没设置输出目录"}
    if not Path(raw).exists():
        Path(raw).mkdir(parents=True, exist_ok=True)
    files.open_path(raw)
    return {"toast": {"text": "已打开输出目录", "tone": "ok"}}


def act_test_api(params: dict) -> dict:
    """测试连接。按当前接口格式发请求，鉴权失败不会被误报成「服务没起来」。"""
    st.settings.absorb(params)            # 先同步界面上还没保存的 provider / key
    key = str(params.get("provider") or s.get("provider") or "openai")
    url = str(params.get("api_url") or s.get("api_url") or "")
    api_key = str(params.get("api_key") or s.get("api_key") or "")
    if not url:
        return {"toast": {"text": "接口地址是空的", "tone": "fail"}}
    try:
        names, detail = llm.models(key, url, api_key=api_key, timeout=5)
    except ValueError as exc:
        st.view.badge("api", "模型未连接", "fail", "bi-plug")
        return {"toast": {"text": str(exc), "tone": "fail"}}
    # 连上了就顺手把模型清单填上——这是用户最想要的那一步，不必再点一次「从接口拉取」
    added = 0
    if names:
        added, _ = catalog.merge(names)
        catalog.save(CATALOG_FILE)
        refresh_catalog()
    hint = f" · 新增 {added} 个模型" if added else (" · 该端点不列模型" if not names else " · 清单已更新")
    st.view.badge("api", f"就绪 · {catalog.current() or s.get('model_name')}", "ok", "bi-cpu")
    return {"toast": {"text": f"连上了（{detail}）{hint}", "tone": "ok"}}


def act_api_preset(params: dict) -> dict:
    """把当前接口格式的默认地址填回表单，默认模型补进清单并选用。"""
    key = str(params.get("provider") or s.get("provider") or "openai")
    d = llm.defaults(key)
    model.set_values(api_url=d["api_url"])
    catalog.add(d["model"], select=True)
    catalog.save(CATALOG_FILE)
    _sync_selected()
    return {"toast": {"text": f"已填 {d['label']} 的默认地址，默认模型已放进清单并选用", "tone": "ok"}}


# ---- 模型清单 ----

def _sync_selected() -> None:
    """清单里选中的 id 写回配置，任务才知道该用哪个。

    model 表单已不再放模型名（改在清单里选），所以不用 set_values。
    """
    mid = catalog.current()
    s.set(model_name=mid)
    s.save()
    refresh_catalog()


def act_models_detect(params: dict) -> dict:
    """连接成功后从接口拉模型。鉴权失败不算「没连上」，报清楚原因。"""
    st.settings.absorb(params)
    try:
        names, detail = modelkit.detect(
            str(s.get("provider") or "openai"),
            str(s.get("api_url") or ""),
            api_key=str(s.get("api_key") or ""),
            timeout=5,
        )
    except ValueError as exc:
        return {"error": str(exc)}
    if not names:
        return {"toast": {"text": f"连上了（{detail}），但这个端点不列模型；用下面的「补录」手工加", "tone": ""}}
    added, kept = catalog.merge(names)
    catalog.save(CATALOG_FILE)
    _sync_selected()
    return {"toast": {"text": f"拉到 {len(names)} 个模型：新增 {added}，已有 {kept}", "tone": "ok"}}


def act_model_save(params: dict) -> dict:
    """补录一条，或给已有条目改名字/备注。"""
    mid = str(params.get("model_id") or "").strip()
    if not mid:
        return {"toast": {"text": "先填模型 id", "tone": "warn"}}
    is_new = catalog.add(mid, name=str(params.get("name") or ""),
                         note=str(params.get("note") or ""), select=True)
    catalog.save(CATALOG_FILE)
    _sync_selected()
    return {"toast": {"text": ("已补录并选用 " if is_new else "已更新 ") + mid, "tone": "ok"}}


def act_model_edit(params: dict) -> dict:
    """把某条的现有名字/备注填进补录表单，改完点「保存」写回。"""
    mid = str(params.get("id") or "")
    entry = catalog.find(mid)
    if entry is None:
        return {"error": f"清单里没有 {mid}"}
    model_edit.set_values(model_id=entry.id, name=entry.name, note=entry.note)
    return {"toast": {"text": "名字和备注已填到下面，改完点「保存」", "tone": ""}}


def act_model_use(params: dict) -> dict:
    mid = str(params.get("id") or "")
    if not catalog.select(mid):
        return {"error": f"清单里没有 {mid}"}
    catalog.save(CATALOG_FILE)
    _sync_selected()
    return {"toast": {"text": f"已选用 {catalog.find(mid).label}", "tone": "ok"}}


def act_model_remove(params: dict) -> dict:
    mid = str(params.get("id") or "")
    if not catalog.remove(mid):
        return {"error": f"清单里没有 {mid}"}
    catalog.save(CATALOG_FILE)
    _sync_selected()
    return {"toast": {"text": f"已删除 {mid}", "tone": "ok"}}


def act_model_move(params: dict) -> dict:
    mid = str(params.get("id") or "")
    delta = int(params.get("delta") or 0)
    if not catalog.move(mid, delta):
        return {"toast": {"text": "已经在边界了", "tone": ""}}
    catalog.save(CATALOG_FILE)
    refresh_catalog()
    return {"toast": {"text": "顺序已调整", "tone": "ok"}}


def act_models_sort(params: dict) -> dict:
    catalog.sort("name")
    catalog.save(CATALOG_FILE)
    refresh_catalog()
    return {"toast": {"text": "已按名称排序", "tone": "ok"}}


# ---- 方案 ----

def _scheme_options() -> list[dict]:
    return [{"label": "（未选）", "value": ""}] + catalog.scheme_options()


def act_scheme_save(params: dict) -> dict:
    name = str(params.get("scheme_name") or "").strip()
    if not name:
        return {"toast": {"text": "先给方案起个名字", "tone": "warn"}}
    if not catalog.save_scheme(name, provider=str(s.get("provider") or ""),
                               api_url=str(s.get("api_url") or "")):
        return {"error": f"方案「{name}」已经存在，不能重名"}
    catalog.save(CATALOG_FILE)
    scheme_edit.set_fields([
        {"key": "scheme_name", "label": "方案名", "placeholder": "例如 识图组 / 纯文本组"},
        {"type": "select", "key": "scheme_pick", "label": "已有方案", "value": name,
         "options": _scheme_options()},
    ])
    refresh_catalog()
    return {"toast": {"text": f"已保存方案「{name}」（{len(catalog.entries)} 个模型）", "tone": "ok"}}


def act_scheme_load(params: dict) -> dict:
    name = str(params.get("name") or params.get("scheme_pick") or "").strip()
    sc = catalog.schemes.get(name)
    if sc is None:
        return {"error": f"没有方案「{name}」"}
    if not catalog.load_scheme(name):
        return {"error": "方案载入失败"}
    sc = catalog.schemes[name]
    # 方案记下当时的接口，载入时提示差异，但不偷偷改地址
    hint = ""
    if sc.api_url and sc.api_url != str(s.get("api_url") or ""):
        hint = " · 注意：这个方案保存时的接口地址与当前不同"
    catalog.save(CATALOG_FILE)
    _sync_selected()
    return {"toast": {"text": f"已载入方案「{name}」 · 当前 {catalog.current() or '未选'}{hint}", "tone": "ok"}}


def act_scheme_delete(params: dict) -> dict:
    name = str(params.get("name") or params.get("scheme_pick") or "").strip()
    if not catalog.delete_scheme(name):
        return {"error": f"没有方案「{name}」"}
    catalog.save(CATALOG_FILE)
    scheme_edit.set_fields([
        {"key": "scheme_name", "label": "方案名", "placeholder": "例如 识图组 / 纯文本组"},
        {"type": "select", "key": "scheme_pick", "label": "已有方案", "value": "",
         "options": _scheme_options()},
    ])
    refresh_catalog()
    return {"toast": {"text": f"已删除方案「{name}」", "tone": "ok"}}


def act_scheme_rename(params: dict) -> dict:
    old = str(params.get("scheme_pick") or "").strip()
    new = str(params.get("scheme_name") or "").strip()
    if not old:
        return {"toast": {"text": "先在「已有方案」里选一个", "tone": "warn"}}
    if not catalog.rename_scheme(old, new):
        return {"error": "新名字为空，或者已经有同名方案"}
    catalog.save(CATALOG_FILE)
    scheme_edit.set_fields([
        {"key": "scheme_name", "label": "方案名", "placeholder": "例如 识图组 / 纯文本组"},
        {"type": "select", "key": "scheme_pick", "label": "已有方案", "value": new,
         "options": _scheme_options()},
    ])
    refresh_catalog()
    return {"toast": {"text": f"已改名为「{new}」", "tone": "ok"}}


def act_model_probe(params: dict) -> dict:
    """按当前接口配置试跑一次。只读，不改任何业务数据。"""
    mid = str(params.get("id") or catalog.current())
    st.settings.absorb(params)
    ok, text = modelkit.probe(
        str(s.get("provider") or "openai"),
        str(s.get("api_url") or ""),
        mid,
        api_key=str(s.get("api_key") or ""),
        timeout=float(s.get("timeout_seconds") or 30),
    )
    label = catalog.find(mid).label if catalog.find(mid) else mid
    body = (
        '<div style="font-size:12px;line-height:1.7">'
        f'<div class="chip {"ok" if ok else "fail"}">{"通了" if ok else "没通"}</div>'
        f'<div style="margin:8px 0 4px;color:var(--ink-3)">{html.escape(label)} · {html.escape(mid)}</div>'
        f'<pre style="white-space:pre-wrap;word-break:break-word;margin:0;font-family:var(--mono);'
        f'font-size:11.5px;color:var(--ink-2)">{html.escape(text)}</pre></div>'
    )
    probe_view.set_html(body)
    probe_view.visible = True
    probe_view.bump()
    return {"toast": {"text": ("试跑通了：" if ok else "试跑失败：") + text[:60],
                      "tone": "ok" if ok else "fail"}}


def act_prompt_apply(params: dict) -> dict:
    key = str(params.get("preset") or "")
    if key not in THEME_PRESETS:
        return {"toast": {"text": "先在上面选一个预设", "tone": "warn"}}
    prompt.set_values(theme_guide=THEME_PRESETS[key])
    return {"toast": {"text": f"已套用「{key}」，可以直接开始，也可以再改", "tone": "ok"}}


def act_prompt_reset(params: dict) -> dict:
    prompt.set_values(system_prompt=DEFAULT_SYSTEM_PROMPT)
    return {"toast": {"text": "系统提示词已恢复默认（点开始或保存后生效）", "tone": ""}}


def act_prompt_preview(params: dict) -> dict:
    text = build_prompt(str(params.get("system_prompt") or s.get("system_prompt") or ""),
                        str(params.get("theme_guide") or ""))
    has_guide = bool(str(params.get("theme_guide") or "").strip())
    body = (
        '<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:9px">'
        f'<span class="chip">{len(text)} 字</span>'
        f'<span class="chip {"ok" if has_guide else ""}">'
        f'{"已启用主题引导" if has_guide else "未启用主题引导"}</span>'
        "</div>"
        '<pre style="white-space:pre-wrap;word-break:break-word;margin:0;'
        'font-family:var(--mono);font-size:11.5px;line-height:1.65;color:var(--ink-2)">'
        f"{html.escape(text)}</pre>"
    )
    preview.set_html(body)
    preview.visible = True
    preview.bump()
    return {"toast": {"text": "这就是实际发出去的内容（不含图片）", "tone": ""}}


st.action("config:open_out", act_open_out)
st.action("api:test", act_test_api)
st.action("api:preset", act_api_preset)
st.action("models:detect", act_models_detect)
st.action("models:sort", act_models_sort)
st.action("model:save", act_model_save)
st.action("model:edit", act_model_edit)
st.action("model:use", act_model_use)
st.action("model:remove", act_model_remove)
st.action("model:move", act_model_move)
st.action("model:probe", act_model_probe)
st.action("scheme:save", act_scheme_save)
st.action("scheme:load", act_scheme_load)
st.action("scheme:delete", act_scheme_delete)
st.action("scheme:rename", act_scheme_rename)
st.action("prompt:apply", act_prompt_apply)
st.action("prompt:reset", act_prompt_reset)
st.action("prompt:preview", act_prompt_preview)


def act_checks_refresh(params: dict) -> dict:
    refresh_checks()
    return {"toast": {"text": "已重新检测", "tone": ""}}


st.action("checks:refresh", act_checks_refresh)

# ============================================================ 任务

def ask_model(image: Path, prompt_text: str, *, on_retry=None, cancel=None) -> str:
    """问一次模型。接口格式的细节全在 velluwork.llm 里，这里只负责准备图片和参数。

    on_retry 是个中性回调 (第几次, 异常)，由调用方决定要不要打日志；
    cancel 是 threading.Event，取消能力属于业务本身，不算壳的接口。
    """
    return llm.chat(
        str(s.get("provider") or "openai"),
        str(s.get("api_url") or ""),
        model=str(s.get("model_name") or ""),
        prompt=prompt_text,
        image_b64=encode_image(
            image, int(s.get("max_image_dimension")), int(s.get("jpeg_quality"))),
        api_key=str(s.get("api_key") or ""),
        timeout=float(s.get("timeout_seconds")),
        retries=int(s.get("max_retries")),
        cancel=cancel,
        on_retry=on_retry,
    )


@st.job("recognize", title="批量识别")
def job_recognize(emit, cancel, params):
    in_raw = str(s.get("input_dir") or "").strip()
    out_raw = str(s.get("output_dir") or "").strip()
    if not in_raw or not out_raw:
        st.view.toast("先填输入目录和输出目录", "fail")
        raise ValueError("输入目录或输出目录为空")

    in_dir, out_dir = Path(in_raw), Path(out_raw)
    if not in_dir.is_dir():
        st.view.toast(f"输入目录不存在：{in_dir}", "fail")
        raise ValueError(f"输入目录不存在：{in_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    st.paths.allow(out_dir)          # 产物在项目外时，结果卡片的下载链接才打得开

    images = order(scan_images(in_dir), str(s.get("sort_by") or "name"))
    if not images:
        st.view.toast("这个目录里没有可识别的图片", "warn")
        raise ValueError(f"没有可识别的图片：{in_dir}")

    fmt = str(s.get("out_format") or "md")
    overwrite = bool(s.get("overwrite"))
    prompt_text = build_prompt(str(s.get("system_prompt") or ""), str(s.get("theme_guide") or ""))
    total = len(images)
    ok = fail = skip = 0
    rows: list[dict] = []
    t0 = time.time()

    emit("log", f"开始：{total} 张 · {SORTS.get(str(s.get('sort_by')), '')} 排序 · "
                f"{fmt.upper()} → {out_dir}")
    emit("log", f"{llm.defaults(s.get('provider'))['label']} · {s.get('api_url')} · "
                f"模型 {s.get('model_name')} · 提示词 {len(prompt_text)} 字"
                + ("（含主题引导）" if str(s.get("theme_guide") or "").strip() else ""))
    ledger.set_items([], note=f"0/{total}")
    results.clear()          # 结果面板只反映这一批，不跟上一批混在一起

    for idx, image in enumerate(images, 1):
        if cancel.is_set():
            emit("log", "收到取消，在处理完上一张后停下")
            break

        target = out_dir / f"{image.stem}.{fmt}"
        emit("progress", {
            "overall": (idx - 1) / total,
            "overall_text": f"{idx - 1}/{total} · 用时 {files.human_time(time.time() - t0)}",
            "current": 0.15,
            "current_text": f"{image.name} · 准备",
            "stats": stats_row(total, ok, fail, skip, t0),
        })

        if target.exists() and not overwrite:
            skip += 1
            rows.append({"label": image.name, "detail": target.name, "value": "已存在"})
            ledger.set_items(rows[-120:], note=f"{len(rows)}/{total}")
            emit("log", f"跳过（已存在）：{target.name}")
            continue

        started = time.time()
        emit("progress", {"current": 0.45, "current_text": f"{image.name} · 等模型返回",
                          "stats": stats_row(total, ok, fail, skip, t0)})
        try:
            text = ask_model(
                image, prompt_text, cancel=cancel,
                on_retry=lambda i, exc: emit("log", f"[重试 {i}] {image.name}：{exc}"),
            )
        except net.Aborted:
            emit("log", f"已取消：{image.name} 的请求已断开")
            break
        except Exception as exc:  # noqa: BLE001
            fail += 1
            msg = f"{type(exc).__name__}：{exc}"
            rows.append({"label": image.name, "detail": msg[:160], "value": "失败", "status": "fail"})
            ledger.set_items(rows[-120:], note=f"{len(rows)}/{total}")
            emit("log", f"[失败] {image.name}：{msg}")
            emit("progress", {"overall": idx / total, "stats": stats_row(total, ok, fail, skip, t0)})
            continue

        try:
            target.write_text(text, encoding="utf-8")
        except OSError as exc:
            fail += 1
            rows.append({"label": image.name, "detail": f"写入失败：{exc}", "value": "失败", "status": "fail"})
            ledger.set_items(rows[-120:], note=f"{len(rows)}/{total}")
            emit("log", f"[失败] 写入 {target.name}：{exc}")
            continue

        ok += 1
        cost = time.time() - started
        rows.append({"label": image.name, "detail": target.name, "value": f"{len(text)} 字",
                     "status": "ok"})
        ledger.set_items(rows[-120:], note=f"{len(rows)}/{total}")
        emit("log", f"成功：{target.name}（{len(text)} 字 · {cost:.1f}s）")
        emit("result", {
            "name": target.name,
            "meta": [{"text": f"{cost:.1f}s"}, {"text": f"{len(text)} 字"},
                     {"text": "完成", "tone": "ok"}],
            "links": [{"label": "打开", "href": st.file_url(target),
                       "icon": "bi-file-earmark-text", "download": True}],
        })
        emit("progress", {
            "overall": idx / total,
            "current": 1.0,
            "stats": stats_row(total, ok, fail, skip, t0),
        })

    cancelled = cancel.is_set()
    emit("progress", {
        "overall": 1.0 if not cancelled else (ok + fail + skip) / max(1, total),
        "overall_text": f"{total} 张 · 成功 {ok} · 跳过 {skip} · 失败 {fail}",
        "current": 1.0,
        "current_text": "已取消" if cancelled else "全部处理完",
        "stats": stats_row(total, ok, fail, skip, t0),
    })
    emit("log", f"{'已取消' if cancelled else '完成'}：成功 {ok} · 跳过 {skip} · 失败 {fail} · "
                f"用时 {files.human_time(time.time() - t0)}")
    if cancelled:
        return False
    if fail and not ok and not skip:
        emit("log", "全部失败。接口连不上时，先看左边「环境自检」那一栏。")
    return True


@st.job("merge", title="合并文本")
def job_merge(emit, cancel, params):
    src_raw = str(params.get("output_dir") or s.get("output_dir") or "").strip()
    if not src_raw:
        st.view.toast("先设置输出目录", "fail")
        raise ValueError("输出目录为空")
    src = Path(src_raw)
    if not src.is_dir():
        raise ValueError(f"目录不存在：{src}")
    st.paths.allow(src)

    name = str(params.get("merge_name") or s.get("merge_name") or "合并-{timestamp}.md").strip()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    name = name.replace("{timestamp}", stamp).replace("{date}", time.strftime("%Y%m%d"))
    if not Path(name).suffix:
        name += ".md"
    target = src / Path(name).name        # 只留文件名，挡住 ../ 之类
    level = max(1, min(6, int(params.get("merge_title") or s.get("merge_title") or 2)))
    sep = bool(params.get("merge_sep") if "merge_sep" in params else s.get("merge_sep"))
    how = str(params.get("merge_sort") or s.get("merge_sort") or "name")

    items = [p for p in src.iterdir()
             if p.is_file() and p.suffix.lower() in TEXT_EXTS and p.resolve() != target.resolve()]
    items = order(items, how)
    if not items:
        st.view.toast("这个目录里没有 .md/.txt", "warn")
        raise ValueError(f"没有可合并的文件：{src}")

    total = len(items)
    t0 = time.time()
    emit("log", f"合并 {total} 个文件 → {target.name}")
    chunks: list[str] = []
    chars = 0
    for idx, p in enumerate(items, 1):
        if cancel.is_set():
            emit("log", "已取消，没有写出文件")
            return False
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            emit("log", f"[失败] 读不了 {p.name}：{exc}")
            continue
        chunk = f"{'#' * level} {p.stem}\n\n{text.strip()}\n"
        chunks.append(chunk)
        chars += len(text)
        emit("progress", {
            "overall": idx / total,
            "overall_text": f"{idx}/{total} 个文件 · {chars} 字",
            "current": 1.0,
            "current_text": p.name,
            "stats": [{"label": "文件", "value": str(total)},
                      {"label": "字数", "value": str(chars)},
                      {"label": "用时", "value": files.human_time(time.time() - t0)}],
        })

    body = ("\n---\n\n" if sep else "\n\n").join(chunks)
    target.write_text(body, encoding="utf-8")
    size = files.human_size(target.stat().st_size)
    emit("log", f"完成：{target.name} · {total} 个文件 · {size}")
    emit("result", {
        "name": target.name,
        "meta": [{"text": f"{total} 个文件"}, {"text": size}, {"text": "已写出", "tone": "ok"}],
        "links": [{"label": "打开", "href": st.file_url(target), "icon": "bi-filetype-md", "download": True}],
    })
    return True


@st.on_finish
def _after_job(job):
    # 任务结束后刷新自检与徽标（模型可能刚刚才起来）
    try:
        refresh_checks()
    except Exception:
        pass


# ============================================================ 启动

if __name__ == "__main__":
    if str(s.get("output_dir") or "").strip():
        st.paths.allow(s.get("output_dir"))
    try:
        refresh_checks()
    except Exception:
        pass
    raise SystemExit(st.run_from_cli())
