"""批量图片 AI 识别 —— velluwork-kit 版（v2）

v1 是 NiceGUI 写的：页面状态绑在 Python 进程里，刷新就丢；日志推送要靠 `ui.timer` 兜住
客户端上下文；暂停/终止靠 cancel 当前 asyncio 任务，全局单例一把梭。

这一版把界面换成 velluwork-kit 的「宿主出 JSON、浏览器照着画」，业务逻辑照旧：

    配置      三块表单（目录 / 模型 / 提示词），「开始」按钮跨面板取值，不用先点保存
    运行      任务在服务端线程里跑；刷新页面、关标签页、换台机器看，进度都一样
    停止      取消 = 做完这张就停（保住产物）；强制停止 = 注入异常，立刻断开请求
    过程      统计格 + 两条进度 + 日志 + 逐图台账
    结果      每张图一张卡，点开就是那个 .md 文件
    环境      模型服务连不连得上、GGUF 在不在、目录可不可写
    顺带      一键拉起 llama-server；把结果合并成单文件（原来 txt-md-merge.js 的活儿）

启动：python app.py            （默认 8280，与 v1 相同）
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
from velluwork import envcheck, files, net, proc
from velluwork.envcheck import FAIL, OK, WARN

APP_VERSION = "0.2.0"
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

# model-start.bat 里的那一行；在界面上可以改，改完会存进 app_settings.json
DEFAULT_SERVICE_CMD = (
    'llama-server -m "D:\\Models\\model\\Qwen3VL-8B-Instruct-Q4_K_M.gguf" '
    '--mmproj "D:\\Models\\mmproj\\mmproj-Qwen3VL-8B-Instruct-F16.gguf" '
    "--host 0.0.0.0 --port 8186 --gpu-layers 32 -c 60000 -t 8 --temp 0.1 "
    "--cache-type-k q4_0 --cache-type-v q4_0 --flash-attn on"
)

DEFAULT_SETTINGS = {
    # 目录与输出
    "input_dir": "",
    "output_dir": "",
    "sort_by": "name",
    "out_format": "md",
    "overwrite": False,
    # 接口与模型
    "api_url": "http://127.0.0.1:8186/v1/chat/completions",
    "model_name": "Qwen3VL-8B",
    "timeout_seconds": 120,
    "max_retries": 3,
    "max_image_dimension": 1920,
    "jpeg_quality": 85,
    "service_cmd": DEFAULT_SERVICE_CMD,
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
)
s = st.settings
s.seed_from(ROOT / "config.json")          # 第一次运行：把 v1 的 config.json 抄过来

notice = st.notice(
    "notice", title="模型服务没连上", tone="warn", icon="bi-plug", col="full-top",
    text="接口探不通。点右边直接拉起本地服务，或先手工运行 model-start.bat。",
    visible=False,
    actions=[
        {"id": "service:start", "label": "启动服务", "icon": "bi-play-circle", "style": "outline sm"},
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
    base = net.base_url(s.get("api_url"))
    ok, detail = net.probe(base + "/models", timeout=2.5)
    return (OK, detail) if ok else (FAIL, f"{detail}（服务没起来？）")


def check_model_file() -> tuple[str, str]:
    """从服务命令里抠出 -m 的路径，看看文件在不在。不加载模型，只 stat。"""
    args = proc.split_cmd(s.get("service_cmd"))
    path = ""
    for i, a in enumerate(args):
        if a in ("-m", "--model", "--model-path") and i + 1 < len(args):
            path = args[i + 1]
            break
    if not path:
        return WARN, "服务命令里没写 -m <模型文件>"
    p = Path(path)
    if p.is_file():
        return OK, f"{p.name} · {files.human_size(p.stat().st_size)}"
    return WARN, f"找不到这个文件：{path}"


checks = st.checks(title="环境自检")
checks.add("python", "Python 解释器", envcheck.check_python)
checks.add("pillow", "Pillow", lambda: envcheck.check_package("Pillow"))
checks.add("api", "模型服务", check_api, action="service:start", action_label="启动服务")
checks.add("model", "模型文件", check_model_file)
checks.add("indir", "输入目录", lambda: dir_state(s.get("input_dir")))
checks.add("outdir", "输出目录", lambda: dir_state(s.get("output_dir"), must_exist=False))

# ---- 目录与输出 ----
cfg = st.form(
    "cfg", title="目录与输出", col="left",
    hint="改完直接点「开始识别」就行：界面上的值会先并进配置再开跑，不需要先保存。",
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
        {"id": "config:save", "label": "保存全部设置", "icon": "bi-check2", "style": "outline sm",
         "from": ["cfg", "model", "prompt", "merge"]},
        {"id": "config:open_out", "label": "打开输出目录", "icon": "bi-folder2-open", "style": "ghost sm"},
    ],
)

# ---- 模型 / 接口 ----
model = st.form(
    "model", title="模型 / 接口", col="left",
    hint="接口是 OpenAI 兼容格式，llama.cpp / Ollama / LM Studio 都能直接填。",
    fields=[
        {"key": "api_url", "label": "接口地址", "value": s.get("api_url"),
         "placeholder": "http://127.0.0.1:8186/v1/chat/completions"},
        {"key": "model_name", "label": "模型名称", "value": s.get("model_name"),
         "placeholder": "Qwen3VL-8B"},
        {"type": "number", "key": "timeout_seconds", "label": "单张超时（秒）",
         "value": s.get("timeout_seconds"), "min": 10, "max": 3600, "step": 10},
        {"type": "number", "key": "max_retries", "label": "最多尝试次数",
         "value": s.get("max_retries"), "min": 1, "max": 10, "hint": "含首次；本机模型正常时 1 次就够"},
        {"type": "number", "key": "max_image_dimension", "label": "图片最大边长（px）",
         "value": s.get("max_image_dimension"), "min": 512, "max": 8000, "step": 128,
         "hint": "越大越清晰也越慢；1920 一般够 OCR"},
        {"type": "number", "key": "jpeg_quality", "label": "JPEG 质量",
         "value": s.get("jpeg_quality"), "min": 50, "max": 95, "step": 5},
        {"type": "textarea", "key": "service_cmd", "label": "本地服务命令", "value": s.get("service_cmd"),
         "hint": "「启动服务」会把这一行拆成参数跑（就是 model-start.bat 里那行）"},
    ],
    buttons=[
        {"id": "api:test", "label": "测试连接", "icon": "bi-plug", "style": "outline sm"},
        {"id": "service:start", "label": "启动服务", "icon": "bi-play-circle", "style": "outline sm"},
        {"id": "service:stop", "label": "停止服务", "icon": "bi-stop-circle", "style": "ghost sm"},
    ],
)

# ---- 提示词 / 主题引导 ----
prompt = st.form(
    "prompt", title="提示词 / 主题引导", col="left",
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

# ---- 运行控制（主区顶部）：按钮跨三块表单取值 ----
run_form = st.form(
    "run", title="运行", col="main", fields=[],
    submit={"id": "recognize", "label": "开始识别", "kind": "job", "icon": "bi-play-fill",
            "from": ["cfg", "model", "prompt"]},
    buttons=[
        {"id": "ctl:cancel", "control": "cancel", "label": "取消（做完这张就停）",
         "icon": "bi-pause", "style": "warn sm"},
        {"id": "ctl:hard", "control": "hard", "label": "强制停止",
         "icon": "bi-stop-fill", "style": "danger sm"},
    ],
    hint="任务在服务端跑：刷新页面、关标签页都不影响，重新打开还能接上进度。",
)

prog = st.progress("progress", col="main", overall_label="总进度", current_label="当前图片")
ledger = st.list("files", title="本批文件", col="main", empty="开始后，这里逐张出现处理结果")
results = st.results("results", title="识别结果", col="main", empty="尚无结果")
preview = st.html("preview", title="最终提示词", col="main")
preview.visible = False
preview.bump()

# ---- 合并成单文件 ----
merge = st.form(
    "merge", title="合并成单文件", col="left",
    hint="把输出目录里的 .md/.txt 按顺序拼成一份，用于游记、讲义这类要通读的场景。",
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

# ---- 侧栏放不下的部分收起来：高频的「目录与输出」常驻，其余折成一行 ----
# 折叠状态由浏览器记着（按面板 id），所以这里给的 collapsed 只是首次的默认值。
# 自检里一旦有 fail，前端会自己展开——折叠着报红等于没报。


def _model_line() -> str:
    """折叠后那一行摘要：模型名 · 接口主机。比整条 URL 好读得多。"""
    name = Path(str(s.get("model_name") or "")).stem or "未选模型"
    host = net.base_url(str(s.get("api_url"))).split("//")[-1].split("/")[0]
    return f"{name} · {host}"


def _prompt_line() -> str:
    guide = str(s.get("theme_guide") or "").strip()
    if not guide:
        return "默认提示词 · 无主题引导"
    return f"默认提示词 · 主题引导 {len(guide)} 字"


checks.collapsible(collapsed=True)
model.collapsible(collapsed=True, summary=_model_line())
prompt.collapsible(collapsed=True, summary=_prompt_line())
merge.collapsible(collapsed=True)

# ============================================================ 动作

_svc = {"proc": None}


def refresh_checks() -> list:
    items = checks.refresh()
    api_item = checks.get("api")
    if api_item is not None and api_item.status == FAIL:
        st.view.badge("api", "模型未连接", "fail", "bi-plug")
        # 横幅说人话，原始报错留在自检那一行里
        notice.show(
            "模型服务没连上",
            f"接口 {net.base_url(str(s.get('api_url')))} 没有应答。点右边直接拉起本地服务，"
            "或先运行 model-start.bat。",
            tone="warn",
        )
    else:
        st.view.badge("api", f"就绪 · {s.get('model_name')}", "ok", "bi-cpu")
        notice.hide()
    return items


def act_save(params: dict) -> dict:
    changed = st.settings.absorb(params)
    st.paths.allow(s.get("output_dir"))
    # 折叠行上的摘要跟着配置走，否则保存完还挂着旧的模型名
    model.summary = _model_line()
    prompt.summary = _prompt_line()
    if not changed:
        return {"toast": {"text": "没有需要保存的改动", "tone": ""}}
    shown = "、".join(changed[:3]) + ("…" if len(changed) > 3 else "")
    return {"toast": {"text": f"已保存 {len(changed)} 项：{shown}", "tone": "ok"}}


def act_open_out(params: dict) -> dict:
    raw = str(s.get("output_dir") or "").strip()
    if not raw:
        return {"error": "还没设置输出目录"}
    if not Path(raw).exists():
        Path(raw).mkdir(parents=True, exist_ok=True)
    files.open_path(raw)
    return {"toast": {"text": "已打开输出目录", "tone": "ok"}}


def act_test_api(params: dict) -> dict:
    url = params.get("api_url") or s.get("api_url")
    base = net.base_url(str(url))
    ok, detail = net.probe(base + "/models", timeout=4)
    if not ok:
        st.view.badge("api", "模型未连接", "fail", "bi-plug")
        return {"toast": {"text": f"连不上 {base}：{detail}", "tone": "fail"}}
    data = net.get_json(base + "/models", timeout=4) or {}
    names = [m.get("id") for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
    hint = f" · 当前模型 {names[0]}" if names else ""
    st.view.badge("api", f"就绪 · {names[0] if names else s.get('model_name')}", "ok", "bi-cpu")
    return {"toast": {"text": f"连上了（{detail}）{hint}", "tone": "ok"}}


def act_service_start(params: dict) -> dict:
    st.settings.absorb(params)
    args = proc.split_cmd(s.get("service_cmd"))
    if not args:
        return {"error": "「本地服务命令」是空的：把 model-start.bat 里那一行贴进来"}
    if st.proc.alive(_svc["proc"]):
        return {"toast": {"text": "服务已经在跑了", "tone": ""}}
    p = st.proc.spawn(args, sink=st.view.log_line, name=Path(args[0]).name)
    if p is None:
        return {"error": f"启动失败：找不到命令 {args[0]}（llama-server 在 PATH 里吗？）"}
    _svc["proc"] = p
    st.view.log_line(f"[服务] 已启动 {args[0]}（pid {p.pid}），加载模型要等几秒")
    return {"toast": {"text": "已启动，加载模型需要一点时间，看日志", "tone": "ok"}}


def act_service_stop(params: dict) -> dict:
    if not st.proc.alive(_svc["proc"]):
        return {"toast": {"text": "没有由本程序启动的服务", "tone": ""}}
    st.proc.kill(_svc["proc"])
    _svc["proc"] = None
    st.view.log_line("[服务] 已停止")
    return {"toast": {"text": "已停止模型服务", "tone": ""}}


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


st.action("config:save", act_save)
st.action("config:open_out", act_open_out)
st.action("api:test", act_test_api)
st.action("service:start", act_service_start)
st.action("service:stop", act_service_stop)
st.action("prompt:apply", act_prompt_apply)
st.action("prompt:reset", act_prompt_reset)
st.action("prompt:preview", act_prompt_preview)


def act_checks_refresh(params: dict) -> dict:
    refresh_checks()
    return {"toast": {"text": "已重新检测", "tone": ""}}


st.action("checks:refresh", act_checks_refresh)

# ============================================================ 任务

def ask_model(image: Path, prompt_text: str, *, on_retry=None, cancel=None) -> str:
    """问一次模型。不依赖 velluwork，去掉壳也能单独调。

    on_retry 是个中性回调 (第几次, 异常)，由调用方决定要不要打日志；
    cancel 是 threading.Event，取消能力属于业务本身，不算壳的接口。
    """
    payload = {
        "model": s.get("model_name"),
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {
                "url": "data:image/jpeg;base64," + encode_image(
                    image, int(s.get("max_image_dimension")), int(s.get("jpeg_quality")))}},
        ]}],
        "max_tokens": 2048,
        "temperature": 0.1,
    }
    data = net.post_json(
        str(s.get("api_url")), payload,
        timeout=float(s.get("timeout_seconds")),
        retries=int(s.get("max_retries")),
        cancel=cancel,
        on_retry=on_retry,
    )
    try:
        return str(data["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError):
        raise RuntimeError(f"响应里没有 choices[0].message.content：{str(data)[:180]}") from None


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
    emit("log", f"接口 {s.get('api_url')} · 模型 {s.get('model_name')} · "
                f"提示词 {len(prompt_text)} 字" + ("（含主题引导）" if str(s.get("theme_guide") or "").strip() else ""))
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
