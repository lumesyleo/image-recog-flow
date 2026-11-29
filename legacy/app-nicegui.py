import os
import re
import sys
import json
import base64
import asyncio
import logging
import time
from pathlib import Path
from datetime import datetime
from PIL import Image
import httpx
from nicegui import ui, app

# ================= 优雅退出处理 =================
_original_excepthook = sys.excepthook


def _custom_excepthook(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt) or issubclass(exc_type, asyncio.CancelledError):
        print("\n[Info] 收到中断信号，服务已安全停止。")
        return
    _original_excepthook(exc_type, exc_value, exc_traceback)


sys.excepthook = _custom_excepthook

# ================= 配置管理 =================
CONFIG_FILE = Path("config.json")

# 【新增】主题引导占位符：系统提示词里的这个标记，会被「主题引导」输入框的内容替换。
# 主题引导留空时，该标记所在的整节会被完整移除（不留占位、也不加任何说明文字）。
THEME_PLACEHOLDER = "{{THEME_GUIDE}}"

DEFAULT_CONFIG = {
    # 基础配置
    "input_dir": "",
    "output_dir": "",
    "sort_by": "name",
    "out_format": "md",
    "overwrite": False,
    # API 与模型配置
    "api_url": "http://127.0.0.1:8186/v1/chat/completions",
    "model_name": "Qwen3VL-8B",
    "timeout_seconds": 120,
    "max_retries": 3,
    "max_image_dimension": 1920,
    # 【新增】主题引导：图片本身无法获取的背景 / 分析方向；留空则只按图片内容解析
    "theme_guide": "",
    # 提示词配置
    "system_prompt": """请仔细分析这张图片，并严格按照以下要求输出结构化结果：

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
}


def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved_config = json.load(f)
                merged = DEFAULT_CONFIG.copy()
                merged.update(saved_config)  # 自动合并，兼容旧版配置文件
                return merged
        except Exception as e:
            logging.warning(f"读取配置文件失败，使用默认配置: {e}")
    return DEFAULT_CONFIG.copy()


def save_config(config: dict):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=4)
        return True
    except Exception as e:
        logging.error(f"保存配置文件失败: {e}")
        return False


# ================= 提示词组合（系统提示词 + 主题引导） =================
def build_prompt(base_prompt: str, theme_guide: str) -> str:
    """把「主题引导」注入系统提示词。

    - 主题引导有内容：在占位符处插入独立的【本次任务背景与额外线索】区块；
      若自定义提示词里没有占位符，则自动插到最前面。
    - 主题引导为空：把占位符所在的整节**完整移除**，
      既不留下占位符，也不会出现任何“未提供线索”之类的说明文字。
    """
    base_prompt = (base_prompt or "").strip()
    theme_guide = (theme_guide or "").strip()

    # ---------- 无引导：移除整节 ----------
    if not theme_guide:
        if THEME_PLACEHOLDER not in base_prompt:
            return base_prompt

        kept = []
        for ln in base_prompt.splitlines():
            if THEME_PLACEHOLDER not in ln:
                kept.append(ln)
                continue
            # 占位符独占一行 → 整行删除；行内出现 → 只摘掉标记本身，保留同行的其他文字
            rest = ln.replace(THEME_PLACEHOLDER, "")
            if rest.strip():
                kept.append(rest)

        # 删除整行后可能留下连续空行，压回正常段落间距
        return re.sub(r'\n{3,}', '\n\n', '\n'.join(kept)).strip()

    # ---------- 有引导：插入区块 ----------
    block = (
        "【本次任务背景与额外线索】\n"
        "（以下内容由使用者提供，用于帮助你理解这批图片的选取背景与分析方向；"
        "请仅将其作为理解依据，不要在输出中复述这段说明。）\n"
        f"{theme_guide}"
    )

    if THEME_PLACEHOLDER in base_prompt:
        return base_prompt.replace(THEME_PLACEHOLDER, block)
    return f"{block}\n\n{base_prompt}"


# ================= 主题引导快捷预设 =================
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

# ================= 全局状态控制 =================
task_state = "idle"
resume_event = asyncio.Event()
resume_event.set()
global_log_component = None
current_run_task = None

# ================= 辅助函数 =================
def bi_icon(name: str, size: str = "1.1em", color: str = "currentColor", gap: str = "6px"):
    return ui.html(
        f'<i class="bi bi-{name}" style="font-size:{size};color:{color};'
        f'vertical-align:middle;margin-right:{gap};"></i>'
    )


def to_int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _stat_box(caption: str, value: str, color: str = 'text-gray-800'):
    """统计小方块，返回内部数值 label 以便运行时更新。"""
    with ui.column().classes('items-center leading-none q-px-md'):
        num_label = ui.label(value).classes(f'text-lg font-bold stat-num {color}')
        ui.label(caption).classes('text-xs text-gray-500')
    return num_label


def get_supported_images(directory: Path) -> list:
    valid_extensions = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff"}
    return [f for f in directory.iterdir() if f.is_file() and f.suffix.lower() in valid_extensions]


def get_creation_time(path: Path) -> float:
    stat = path.stat()
    if sys.platform == 'win32':
        return stat.st_ctime
    try:
        return stat.st_birthtime
    except AttributeError:
        return stat.st_mtime


def get_exif_shoot_date(path: Path) -> float:
    try:
        with Image.open(path) as img:
            exif_data = img._getexif()
            if exif_data:
                date_str = exif_data.get(36867)
                if date_str:
                    dt = datetime.strptime(date_str, "%Y:%m:%d %H:%M:%S")
                    return dt.timestamp()
    except Exception:
        pass
    return 0.0


def sort_images(images: list, sort_by: str) -> list:
    if sort_by == "name":
        return sorted(images, key=lambda x: x.name)
    elif sort_by == "mtime":
        return sorted(images, key=lambda x: x.stat().st_mtime)
    elif sort_by == "ctime":
        return sorted(images, key=lambda x: get_creation_time(x))
    elif sort_by == "shoot_date":
        def sort_key(x):
            shoot_ts = get_exif_shoot_date(x)
            return shoot_ts if shoot_ts > 0 else x.stat().st_mtime
        return sorted(images, key=sort_key)
    return images


def prepare_image_base64(path: Path, max_dim: int) -> tuple[str, str]:
    with Image.open(path) as img:
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        import io
        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=85)
        return "image/jpeg", base64.b64encode(buffer.getvalue()).decode('utf-8')


async def call_ai_api_async(image_path: Path, api_url: str, model_name: str, prompt: str,
                             timeout: int, max_retries: int, max_dim: int) -> str:
    mime_type, base64_str = prepare_image_base64(image_path, max_dim)
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{base64_str}"}}
        ]}],
        "max_tokens": 2048, "temperature": 0.1
    }
    async with httpx.AsyncClient() as client:
        last_error = None
        for attempt in range(max_retries):
            try:
                response = await client.post(api_url, json=payload, timeout=timeout)
                response.raise_for_status()
                return response.json()["choices"][0]["message"]["content"]
            except Exception as e:
                last_error = e
                logging.warning(f"API 请求失败 ({attempt + 1}/{max_retries}): {e}")
                if attempt == max_retries - 1:
                    raise
                await asyncio.sleep(2)
        raise last_error if last_error else RuntimeError("未知错误")


# ================= 日志 Handler (已加固防页面刷新报错) =================
class NiceGuiLogHandler(logging.Handler):
    def emit(self, record):
        msg = self.format(record)

        def _safe_push():
            try:
                if global_log_component is not None:
                    global_log_component.push(msg)
            except Exception:
                # 组件可能已被销毁或页面已关闭，静默忽略
                pass

        try:
            # 核心修复：如果当前没有活动的客户端上下文（例如页面已刷新或关闭），
            # ui.timer 的初始化会抛出 RuntimeError，捕获后静默忽略。
            ui.timer(0.01, _safe_push, once=True)
        except RuntimeError:
            pass
        except Exception:
            pass


logger = logging.getLogger("BatchAI")
logger.setLevel(logging.INFO)
logger.handlers.clear()
logger.addHandler(NiceGuiLogHandler())
logger.handlers[0].setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))

# ================= UI 构建 =================
@ui.page('/')
def index():
    global global_log_component, task_state, current_run_task

    ui.add_head_html(
        '<link rel="stylesheet" '
        'href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css">')

    ui.add_css("""
        .nice-scroll { scrollbar-width: thin; scrollbar-color: #cbd5e1 transparent; }
        .nice-scroll::-webkit-scrollbar { width: 8px; height: 8px; }
        .nice-scroll::-webkit-scrollbar-thumb { background: #cbd5e1; border-radius: 8px; }
        .nice-scroll::-webkit-scrollbar-thumb:hover { background: #94a3b8; }
        .nice-scroll::-webkit-scrollbar-track { background: transparent; }
        .wb-card { box-shadow: 0 1px 2px rgba(15,23,42,.06), 0 1px 3px rgba(15,23,42,.04); }
        .stat-num { font-variant-numeric: tabular-nums; }
    """)

    config = load_config()

    # ================= 外层骨架（占满视口，内部各栏独立滚动） =================
    with ui.element('div').classes('w-full h-screen flex flex-col overflow-hidden bg-gray-50'):

        # ---------------- 顶部吸顶栏 ----------------
        with ui.element('header').classes(
                'w-full shrink-0 bg-white border-b border-gray-200 px-4 py-2.5 '
                'flex items-center justify-between gap-3 flex-wrap z-10'):
            with ui.row().classes('items-center gap-3 min-w-0'):
                ui.html('<i class="bi bi-images" style="font-size:1.6rem;color:#2563eb;"></i>')
                with ui.column().classes('gap-0 min-w-0'):
                    ui.label('批量图片 AI 识别').classes('text-lg font-bold text-gray-800 leading-tight')
                    ui.label('本地批量识图 · OCR + 视觉分析 · 支持主题引导').classes(
                        'text-xs text-gray-500 leading-tight')
            with ui.row().classes('items-center gap-2'):
                status_badge = ui.badge('就绪', color='grey-6').classes('text-sm px-3 py-1')
                ui.button('预览提示词', on_click=lambda: open_prompt_preview()).props(
                    'flat no-caps color=grey-7 icon=visibility')
                ui.button('保存配置', on_click=lambda: save_config_action()).props(
                    'unelevated no-caps color=primary icon=save')

        # ---------------- 主体：左配置 / 右运行 ----------------
        with ui.element('main').classes(
                'w-full flex-1 min-h-0 flex flex-col md:flex-row gap-4 p-4 '
                'overflow-y-auto md:overflow-hidden nice-scroll'):

            # ============ 左侧：配置面板 ============
            with ui.column().classes(
                    'w-full md:w-[380px] lg:w-[430px] shrink-0 gap-3 '
                    'md:h-full md:overflow-y-auto md:pr-1 nice-scroll'):

                with ui.tabs().classes('w-full text-gray-700') as config_tabs:
                    tab_basic = ui.tab('基础设置')
                    tab_model = ui.tab('模型 / API')
                    tab_prompt = ui.tab('提示词 / 主题引导')

                with ui.tab_panels(config_tabs).classes('w-full bg-transparent q-pa-none'):

                    # ---------- Tab 1：基础设置 ----------
                    with ui.tab_panel(tab_basic).classes('q-pa-none'):
                        with ui.card().classes('w-full wb-card'):
                            ui.label('目录与输出').classes('text-base font-bold text-primary q-mb-sm')
                            with ui.column().classes('w-full gap-1'):
                                with ui.row().classes('w-full items-center gap-1'):
                                    bi_icon('folder', color='#0d6efd', gap='2px')
                                    ui.label('输入目录').classes('text-sm text-gray-600')
                                input_dir = ui.input(placeholder=r'D:\Images').classes('w-full')
                                input_dir.value = config.get('input_dir', '')

                                with ui.row().classes('w-full items-center gap-1 q-pt-sm'):
                                    bi_icon('folder-symlink', color='#198754', gap='2px')
                                    ui.label('输出目录').classes('text-sm text-gray-600')
                                output_dir = ui.input(placeholder=r'D:\Output').classes('w-full')
                                output_dir.value = config.get('output_dir', '')

                                with ui.row().classes('w-full gap-2 q-pt-sm'):
                                    sort_by = ui.select(
                                        options={'name': '名称', 'mtime': '修改日期',
                                                 'ctime': '创建日期', 'shoot_date': '拍摄日期'},
                                        value=config.get('sort_by', 'name')).classes('col')
                                    out_format = ui.select(
                                        options={'md': 'Markdown (.md)', 'txt': '纯文本 (.txt)'},
                                        value=config.get('out_format', 'md')).classes('col')

                                overwrite = ui.checkbox('覆盖已存在的输出文件',
                                                        value=config.get('overwrite', False))

                        scan_hint = ui.label('尚未扫描').classes('text-xs text-gray-500 q-mt-sm')

                        def scan_input_dir():
                            raw = (input_dir.value or '').strip()
                            if not raw:
                                scan_hint.text = '请先填写输入目录'
                                ui.notify('请先填写输入目录', type='warning')
                                return
                            p = Path(raw)
                            if not p.is_dir():
                                scan_hint.text = '输入目录无效'
                                ui.notify('输入目录无效', type='negative')
                                return
                            try:
                                imgs = sort_images(get_supported_images(p), sort_by.value)
                            except Exception as e:
                                scan_hint.text = '扫描失败'
                                ui.notify(f'扫描失败: {e}', type='negative')
                                return
                            first = f"，首张：{imgs[0].name}" if imgs else ""
                            scan_hint.text = f"共发现 {len(imgs)} 张可识别图片{first}"
                            ui.notify(f'共发现 {len(imgs)} 张图片',
                                      type='positive' if imgs else 'warning')

                        ui.button('扫描输入目录', on_click=scan_input_dir).props(
                            'outline no-caps color=primary icon=search full-width q-mt-sm')

                    # ---------- Tab 2：模型 / API ----------
                    with ui.tab_panel(tab_model).classes('q-pa-none'):
                        with ui.card().classes('w-full wb-card'):
                            ui.label('API 与模型设置').classes('text-base font-bold text-primary q-mb-sm')
                            with ui.column().classes('w-full gap-1'):
                                ui.label('API 地址').classes('text-sm text-gray-600')
                                api_url = ui.input(
                                    placeholder='http://127.0.0.1:8186/v1/chat/completions').classes('w-full')
                                api_url.value = config.get('api_url', '')

                                ui.label('模型名称').classes('text-sm text-gray-600 q-pt-sm')
                                model_name = ui.input(placeholder='Qwen3VL-8B').classes('w-full')
                                model_name.value = config.get('model_name', '')

                                with ui.row().classes('w-full gap-2 q-pt-sm'):
                                    with ui.column().classes('col gap-1'):
                                        ui.label('超时(秒)').classes('text-xs text-gray-600')
                                        timeout_sec = ui.number(min=10, step=10, format='%d').classes('w-full')
                                        timeout_sec.value = config.get('timeout_seconds', 120)
                                    with ui.column().classes('col gap-1'):
                                        ui.label('重试次数').classes('text-xs text-gray-600')
                                        max_retries = ui.number(min=0, max=10, step=1,
                                                                 format='%d').classes('w-full')
                                        max_retries.value = config.get('max_retries', 3)

                                with ui.column().classes('w-full gap-1 q-pt-sm'):
                                    ui.label('图片最大边长(px，越大越清晰但越慢)').classes(
                                        'text-xs text-gray-600')
                                    max_dim = ui.number(min=512, max=8000, step=128,
                                                        format='%d').classes('w-full')
                                    max_dim.value = config.get('max_image_dimension', 1920)

                    # ---------- Tab 3：提示词 / 主题引导 ----------
                    with ui.tab_panel(tab_prompt).classes('q-pa-none'):
                        with ui.column().classes('w-full gap-3'):

                            # 【新增】主题引导卡片
                            with ui.card().classes('w-full wb-card'):
                                with ui.row().classes('w-full items-center justify-between q-mb-xs'):
                                    ui.label('主题引导（选填）').classes(
                                        'text-base font-bold text-amber-700')
                                    ui.button('清空', on_click=lambda: theme_area.set_value('')).props(
                                        'flat dense no-caps color=grey-6 size=sm')

                                ui.label('描述图片的选取背景、分析方向等图片本身无法获取、'
                                         '或可能对应多个方向的信息。留空则只根据图片内容解析。').classes(
                                    'text-xs text-gray-500 q-mb-sm leading-relaxed')

                                theme_area = ui.textarea().classes('w-full').props(
                                    'rows=5 outlined autogrow placeholder="例如：这批图片来自同一次云南旅行，'
                                    '请按拍摄顺序整理成游记；地点不确定时不要猜，只写“图片中未体现”。"')
                                theme_area.value = config.get('theme_guide', '')

                                with ui.row().classes('w-full items-end gap-2 q-mt-sm'):
                                    preset_select = ui.select(options=list(THEME_PRESETS.keys()),
                                                              label='快捷预设').classes('col')
                                    preset_select.value = None

                                    def apply_preset():
                                        key = preset_select.value
                                        if not key:
                                            ui.notify('请先选择一个预设', type='warning')
                                            return
                                        theme_area.set_value(THEME_PRESETS[key])
                                        ui.notify(f'已套用预设：{key}（可继续手动修改）', type='info')

                                    ui.button('套用', on_click=apply_preset).props(
                                        'outline no-caps color=amber-8').classes('col')

                                theme_state = ui.label('').classes('text-xs text-gray-500 q-mt-sm')

                                def refresh_theme_state():
                                    text = (theme_area.value or '').strip()
                                    if text:
                                        theme_state.text = f'当前生效：已启用主题引导（{len(text)} 字）'
                                        theme_state.classes('text-xs text-amber-700 font-medium q-mt-sm')
                                    else:
                                        theme_state.text = '当前生效：未填写 → 仅依据图片内容解析'
                                        theme_state.classes('text-xs text-gray-500 q-mt-sm')

                                refresh_theme_state()
                                theme_area.on('update:model-value',
                                              lambda _: refresh_theme_state())

                            # 系统提示词卡片
                            with ui.card().classes('w-full wb-card'):
                                with ui.row().classes('w-full items-center justify-between q-mb-xs'):
                                    ui.label('系统提示词').classes('text-base font-bold text-primary')

                                    def restore_prompt():
                                        prompt_area.set_value(DEFAULT_CONFIG['system_prompt'])
                                        ui.notify('已恢复预设提示词（需点击右上角「保存配置」生效）',
                                                  type='info')

                                    ui.button('恢复预设', on_click=restore_prompt).props(
                                        'flat dense no-caps color=secondary size=sm')

                                ui.label(f'提示词中的 {THEME_PLACEHOLDER} 代表「主题引导」插入位置：'
                                         '填写时该位置出现引导内容，留空时该位置整节消失（不留占位符）。'
                                         '若自定义提示词里没有该占位符，填写时会自动插到最前面。').classes(
                                    'text-xs text-gray-500 q-mb-sm leading-relaxed')
                                prompt_area = ui.textarea().classes('w-full font-mono text-xs').props(
                                    'rows=12 outlined autogrow')
                                prompt_area.value = config.get('system_prompt',
                                                               DEFAULT_CONFIG['system_prompt'])

            # ============ 右侧：运行与日志 ============
            with ui.column().classes(
                    'w-full flex-1 min-w-0 gap-3 md:h-full md:min-h-0 md:overflow-hidden'):

                # ---------- 状态与统计 ----------
                with ui.card().classes('w-full wb-card shrink-0'):
                    with ui.row().classes('w-full items-center justify-between gap-3 flex-wrap'):
                        with ui.row().classes('items-center gap-2 min-w-0'):
                            ui.label('运行状态').classes('text-sm text-gray-500 shrink-0')
                            status_label = ui.label('就绪').classes('text-base font-bold text-gray-800')
                        with ui.row().classes('items-center'):
                            stat_total = _stat_box('总数', '0')
                            stat_ok = _stat_box('成功', '0', 'text-emerald-600')
                            stat_fail = _stat_box('失败', '0', 'text-red-600')
                            stat_cost = _stat_box('耗时', '0s', 'text-gray-700')
                    progress_bar = ui.linear_progress(value=0, show_value=False).classes('w-full q-mt-sm')

                # ---------- 控制按钮 ----------
                with ui.card().classes('w-full wb-card shrink-0'):
                    with ui.row().classes('w-full justify-center gap-3'):
                        btn_start = ui.button('开始执行').props(
                            'unelevated no-caps color=primary icon=play_arrow size=lg')
                        btn_pause = ui.button('暂停').props(
                            'unelevated no-caps color=warning icon=pause size=lg disable')
                        btn_stop = ui.button('终止').props(
                            'unelevated no-caps color=negative icon=stop size=lg disable')

                # ---------- 日志 ----------
                with ui.card().classes('w-full wb-card grow min-h-0 flex flex-col'):
                    with ui.row().classes('w-full items-center justify-between q-mb-sm shrink-0'):
                        ui.label('执行日志').classes('text-base font-bold text-gray-800')
                        ui.button('清空', on_click=lambda: log_component.clear()).props(
                            'flat dense no-caps color=grey-6 size=sm icon=delete_sweep')
                    log_component = ui.log(max_lines=500).classes(
                        'w-full nice-scroll font-mono text-xs rounded-lg grow')
                    log_component.style('background:#0f172a;color:#e2e8f0;padding:12px;'
                                        'flex:1 1 auto;min-height:0;overflow-y:auto;')
                    global_log_component = log_component

    # ================= 提示词预览弹窗 =================
    with ui.dialog() as preview_dialog, ui.card().classes('w-[720px] max-w-[94vw]'):
        with ui.row().classes('w-full items-center justify-between q-mb-xs'):
            ui.label('本次实际发送的提示词').classes('text-lg font-bold text-gray-800')
            ui.button('', on_click=preview_dialog.close).props('flat round dense icon=close color=grey-7')
        ui.label('= 系统提示词 + 主题引导 组合后的最终结果').classes('text-xs text-gray-500 q-mb-sm')
        preview_area = ui.textarea().classes('w-full font-mono text-xs').props('rows=18 outlined readonly')

    # ================= 行为逻辑 =================
    def save_config_action():
        current_config = {
            "input_dir": input_dir.value,
            "output_dir": output_dir.value,
            "sort_by": sort_by.value,
            "out_format": out_format.value,
            "overwrite": overwrite.value,
            "api_url": api_url.value,
            "model_name": model_name.value,
            "timeout_seconds": to_int(timeout_sec.value, 120),
            "max_retries": to_int(max_retries.value, 3),
            "max_image_dimension": to_int(max_dim.value, 1920),
            "theme_guide": theme_area.value or "",
            "system_prompt": prompt_area.value,
        }
        if save_config(current_config):
            ui.notify('所有配置已保存至 config.json', type='positive')
        else:
            ui.notify('保存失败，请检查权限', type='negative')

    def open_prompt_preview():
        preview_area.set_value(build_prompt(prompt_area.value, theme_area.value))
        preview_dialog.open()

    def set_status(text: str, badge_color: str = 'grey-6', text_color: str = 'text-gray-800'):
        status_label.text = text
        status_label.classes(f'text-base font-bold {text_color}')
        status_badge.text = text
        status_badge.props(f'color={badge_color}')

    def update_buttons_state():
        if task_state in ["idle", "stopped"]:
            btn_start.props('disable=false label="开始执行" icon=play_arrow')
            btn_pause.props('disable=true')
            btn_stop.props('disable=true')
        elif task_state == "running":
            btn_start.props('disable=true')
            btn_pause.props('disable=false label="暂停" icon=pause')
            btn_stop.props('disable=false')
        elif task_state == "paused":
            btn_start.props('disable=false label="恢复执行" icon=play_arrow')
            btn_pause.props('disable=true')
            btn_stop.props('disable=false')

    async def run_task():
        global task_state, current_run_task

        if current_run_task is None:
            current_run_task = asyncio.current_task()

        if task_state == "paused":
            task_state = "running"
            resume_event.set()
            set_status('已恢复执行...', 'primary')
            logger.info("任务已恢复。")
            update_buttons_state()
            return

        raw_in = (input_dir.value or '').strip()
        raw_out = (output_dir.value or '').strip()
        if not raw_in or not raw_out:
            return ui.notify('请先填写输入目录与输出目录', type='negative')

        in_dir, out_dir = Path(raw_in), Path(raw_out)
        if not in_dir.is_dir():
            return ui.notify('输入目录无效', type='negative')
        if not out_dir.exists():
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                return ui.notify(f'无法创建输出目录: {e}', type='negative')

        images = get_supported_images(in_dir)
        if not images:
            return ui.notify('未找到图片', type='warning')

        sorted_images = sort_images(images, sort_by.value)
        total = len(sorted_images)
        success_count, fail_count = 0, 0

        task_state = "running"
        resume_event.set()
        update_buttons_state()
        set_status(f'正在处理 (0/{total})...', 'primary', 'text-primary')
        progress_bar.value = 0
        stat_total.set_text(str(total))
        stat_ok.set_text('0')
        stat_fail.set_text('0')
        stat_cost.set_text('0s')
        log_component.clear()

        current_api_url = api_url.value
        current_model = model_name.value
        # 【新增】系统提示词 + 主题引导 组合
        current_prompt = build_prompt(prompt_area.value, theme_area.value)
        current_timeout = to_int(timeout_sec.value, 120)
        current_retries = to_int(max_retries.value, 3)
        current_max_dim = to_int(max_dim.value, 1920)

        logger.info(f"开始处理 {total} 张图片。模型: {current_model}")
        if (theme_area.value or '').strip():
            logger.info("已启用主题引导，将结合额外线索进行分析。")
        else:
            logger.info("未设置主题引导，仅依据图片内容解析。")

        t0 = time.perf_counter()

        try:
            for idx, img_path in enumerate(sorted_images, 1):
                if task_state == "stopped":
                    break

                await resume_event.wait()

                if task_state == "stopped":
                    break

                set_status(f'处理中: {img_path.name} ({idx}/{total})', 'primary', 'text-primary')
                progress_bar.value = (idx - 1) / total * 100
                stat_cost.set_text(f'{int(time.perf_counter() - t0)}s')

                output_path = out_dir / (img_path.stem + f".{out_format.value}")
                if output_path.exists() and not overwrite.value:
                    logger.info(f"跳过（已存在）: {img_path.name}")
                    success_count += 1
                    stat_ok.set_text(str(success_count))
                    progress_bar.value = idx / total * 100
                    continue

                try:
                    logger.info(f"识别中: {img_path.name}")
                    ai_text = await call_ai_api_async(img_path, current_api_url, current_model,
                                                      current_prompt, current_timeout,
                                                      current_retries, current_max_dim)
                    with open(output_path, "w", encoding="utf-8") as f:
                        f.write(ai_text)
                    logger.info(f"成功: {output_path.name}")
                    success_count += 1
                except asyncio.CancelledError:
                    logger.warning(f"在识别 {img_path.name} 时收到取消信号，已中断 API 请求。")
                    raise
                except Exception as e:
                    logger.error(f"失败 {img_path.name}: {e}")
                    fail_count += 1

                stat_ok.set_text(str(success_count))
                stat_fail.set_text(str(fail_count))
                progress_bar.value = idx / total * 100
                stat_cost.set_text(f'{int(time.perf_counter() - t0)}s')
                await asyncio.sleep(0.05)

            if task_state != "stopped":
                progress_bar.value = 100
                set_status(f'完成! 成功: {success_count}, 失败: {fail_count}',
                           'positive', 'text-emerald-700')
                logger.info(f"批次完成！成功: {success_count}, 失败: {fail_count}")
                ui.notify('批次处理完成', type='positive')
            stat_cost.set_text(f'{int(time.perf_counter() - t0)}s')

        except asyncio.CancelledError:
            logger.warning("批次任务已被强制终止，已断开当前 API 连接。")
            set_status('已终止', 'negative', 'text-red-600')
            ui.notify('任务已终止', type='warning')
        finally:
            task_state = "idle"
            current_run_task = None
            update_buttons_state()

    def pause_resume_task():
        global task_state
        if task_state == "running":
            task_state = "paused"
            resume_event.clear()
            set_status('已暂停', 'warning', 'text-amber-700')
            logger.info("任务已暂停。")
            update_buttons_state()

    def stop_task():
        global task_state, current_run_task
        if task_state in ["running", "paused"]:
            task_state = "stopped"
            resume_event.set()
            set_status('正在终止...', 'negative', 'text-red-600')
            logger.warning("收到终止指令，正在强制取消当前 API 请求...")
            update_buttons_state()

            if current_run_task and not current_run_task.done():
                current_run_task.cancel()

    btn_start.on_click(run_task)
    btn_pause.on_click(pause_resume_task)
    btn_stop.on_click(stop_task)


if __name__ in {"__main__", "__mp_main__"}:
    ALLOW_REMOTE_ACCESS = False
    host_ip = '0.0.0.0' if ALLOW_REMOTE_ACCESS else '127.0.0.1'

    # 通过此开关控制是否开启代码热重载。
    # 设为 False 可避免编辑器「自动保存」功能导致的频繁页面刷新。
    # 修改代码后，需手动重启程序生效。
    ENABLE_HOT_RELOAD = False

    try:
        ui.run(
            title='批量图片 AI 识别',
            port=8280,
            reload=ENABLE_HOT_RELOAD,
            native=False,
            host=host_ip,
            dark=False,
            uvicorn_logging_level='warning'
        )
    except (KeyboardInterrupt, SystemExit):
        print("\n[Info] 程序已退出。")
        sys.exit(0)
