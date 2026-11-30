"""模型清单：探到的和手填的放一起，选一个来用，试跑一次看它答什么。

为什么单独拎出来：`llm.models()` 能把接口上的模型名拉回来，但拉回来之后那堆事——
去重、改名、写备注（比如 llama.cpp 的 mmproj 跟主模型怎么配）、记住当前用哪个、
本机保存、点一下试跑——每个要调模型的项目都得再写一遍。这里收成一个 Catalog，
纯数据，不认识 Studio，不读配置，不 emit；剥壳之后照样能单测。

设计边界：

* 清单里每条只存三样东西：`id`（请求里发的模型名）、`name`（给人看的名字）、
  `note`（备注，mmproj 配对、模型族什么的，不进请求）。
* `source` 记它是探到的还是手填的，只为展示；`merge()` 不覆盖用户改过的 name/note。
* mmproj 这类「主模型 + 投影模型」的拆分是**服务端的事**：对外只有一个 id，
  API 看不见投影文件。所以这里不建两个字段，而是让你把配对写进 note，
  启动脚本那边该传 --mmproj 还传——框架不假装自己管得了服务进程。
* 试跑走 `llm.chat`，只发一条短文本、默认不带图。视觉模型要不要带图由调用方
  决定（传 `image_b64`）；试跑失败返回 (False, 原因)，不抛异常，方便直接塞进 toast。
* 「方案」是清单的一份命名快照（entries + selected），用来在同一接口下存几组不同
  的模型。名字不能重复；方案不存接口地址和 Key，免得切换时偷偷改了调用目标。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import llm

DETECTED = "detected"
MANUAL = "manual"


@dataclass
class Entry:
    id: str
    name: str = ""
    note: str = ""
    source: str = MANUAL

    @property
    def label(self) -> str:
        """显示名。没起名字就退回 id，免得界面上出现空白行。"""
        return self.name.strip() or self.id

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Scheme:
    """一份命名方案：某个场景下的一组模型，以及其中当前用的那个。"""

    name: str
    entries: list[Entry] = field(default_factory=list)
    selected: str = ""
    provider: str = ""
    api_url: str = ""

    def as_dict(self) -> dict:
        return {
            "entries": [e.as_dict() for e in self.entries],
            "selected": self.selected,
            "provider": self.provider,
            "api_url": self.api_url,
        }

    @classmethod
    def from_dict(cls, name: str, raw: dict) -> "Scheme":
        data = raw if isinstance(raw, dict) else {}
        entries = []
        for item in data.get("entries") or []:
            if not isinstance(item, dict) or not str(item.get("id") or "").strip():
                continue
            entries.append(Entry(
                id=str(item["id"]).strip(),
                name=str(item.get("name") or "").strip(),
                note=str(item.get("note") or "").strip(),
                source="manual" if item.get("source") == MANUAL else DETECTED,
            ))
        selected = str(data.get("selected") or "").strip()
        if not any(e.id == selected for e in entries):
            selected = entries[0].id if entries else ""
        return cls(
            name=name, entries=entries, selected=selected,
            provider=str(data.get("provider") or "").strip(),
            api_url=str(data.get("api_url") or "").strip(),
        )


@dataclass
class Catalog:
    """一份模型清单。entries 顺序即界面顺序，selected 是正在用的 id。

    schemes 是命名方案的集合：同一接口下可以有几组不同的模型（比如识图组 /
    文本组），存成方案后一键切换。名字唯一，不能重名。
    """

    entries: list[Entry] = field(default_factory=list)
    selected: str = ""
    schemes: dict[str, Scheme] = field(default_factory=dict)

    # ---------- 增删改造 ----------

    def find(self, model_id: str) -> Entry | None:
        want = str(model_id or "").strip()
        for e in self.entries:
            if e.id == want:
                return e
        return None

    def add(self, model_id: str, *, name: str = "", note: str = "",
            source: str = MANUAL, select: bool = False) -> bool:
        """加一条。id 重复的只补名字/备注，不动 source，返回是否是新条目。"""
        model_id = str(model_id or "").strip()
        if not model_id:
            return False
        found = self.find(model_id)
        if found:
            if name:
                found.name = str(name).strip()
            if note:
                found.note = str(note).strip()
            new = False
        else:
            self.entries.append(Entry(
                id=model_id, name=str(name or "").strip(),
                note=str(note or "").strip(), source=source,
            ))
            new = True
        if select or not self.selected:
            self.selected = model_id
        return new

    def remove(self, model_id: str) -> bool:
        e = self.find(model_id)
        if e is None:
            return False
        self.entries.remove(e)
        if self.selected == e.id:
            self.selected = self.entries[0].id if self.entries else ""
        return True

    def rename(self, model_id: str, *, name: str = "", note: str | None = None) -> bool:
        """改显示名和备注。note 传 None 表示不改，传空串表示清空。"""
        e = self.find(model_id)
        if e is None:
            return False
        e.name = str(name or "").strip()
        if note is not None:
            e.note = str(note).strip()
        return True

    def select(self, model_id: str) -> bool:
        if not self.find(model_id):
            return False
        self.selected = str(model_id).strip()
        return True

    def merge(self, ids: list[str], *, source: str = DETECTED) -> tuple[int, int]:
        """把接口探测到的 id 合进来。返回 (新增数, 已存在数)。

        已存在的条目不覆盖 name/note——那是用户改过的；也不清掉手填的条目，
        因为有些端点列不出全部模型，甚至根本不提供 /models。
        """
        added = 0
        kept = 0
        for raw in ids or []:
            mid = str(raw or "").strip()
            if not mid:
                continue
            if self.add(mid, source=source):
                added += 1
            else:
                kept += 1
        return added, kept

    def clear_detected(self) -> int:
        """只删探来的条目，手填的留着。删除后若选中项没了就改选第一条。"""
        gone = [e.id for e in self.entries if e.source == DETECTED]
        self.entries = [e for e in self.entries if e.source != DETECTED]
        if self.selected in gone:
            self.selected = self.entries[0].id if self.entries else ""
        return len(gone)

    # ---------- 排序 ----------

    def move(self, model_id: str, delta: int) -> bool:
        """把一条上下挪。delta 为 -1 上移、+1 下移；到边界返回 False。"""
        for i, e in enumerate(self.entries):
            if e.id == str(model_id or "").strip():
                j = i + int(delta)
                if 0 <= j < len(self.entries):
                    self.entries[i], self.entries[j] = self.entries[j], self.entries[i]
                    return True
                return False
        return False

    def sort(self, by: str = "name") -> None:
        """按显示名或 id 重排。不改选中项，中文按拼音排不了，按 codepoint 走。"""
        key = str(by or "name").strip().lower()
        if key not in ("name", "id", "selected"):
            key = "name"
        if key == "id":
            self.entries.sort(key=lambda e: e.id.lower())
        elif key == "selected":
            # 当前用的排最前，其余按显示名
            cur = self.current()
            self.entries.sort(key=lambda e: (e.id != cur, e.label.lower()))
        else:
            self.entries.sort(key=lambda e: e.label.lower())

    # ---------- 方案 ----------

    def save_scheme(self, name: str, *, provider: str = "", api_url: str = "",
                    overwrite: bool = False) -> bool:
        """把当前清单存成方案。重名返回 False，除非显式 overwrite。"""
        name = str(name or "").strip()
        if not name:
            return False
        if name in self.schemes and not overwrite:
            return False
        self.schemes[name] = Scheme(
            name=name, entries=[Entry(**e.as_dict()) for e in self.entries],
            selected=self.current(), provider=str(provider or "").strip(),
            api_url=str(api_url or "").strip(),
        )
        return True

    def load_scheme(self, name: str) -> bool:
        """载入方案：清单换成那份快照，选中项一起恢复。不存在返回 False。"""
        sc = self.schemes.get(str(name or "").strip())
        if sc is None:
            return False
        self.entries = [Entry(**e.as_dict()) for e in sc.entries]
        self.selected = sc.selected if any(e.id == sc.selected for e in self.entries) else (
            self.entries[0].id if self.entries else "")
        return True

    def delete_scheme(self, name: str) -> bool:
        return self.schemes.pop(str(name or "").strip(), None) is not None

    def rename_scheme(self, old: str, new: str) -> bool:
        """改名。新名字不能与现有方案同名（也不能为空）。"""
        old, new = str(old or "").strip(), str(new or "").strip()
        if old not in self.schemes or not new or new == old or new in self.schemes:
            return False
        sc = self.schemes.pop(old)
        sc.name = new
        self.schemes[new] = sc
        return True

    def scheme_options(self) -> list[dict]:
        """给 form 的 select 字段直接用的方案选项。"""
        return [{"label": n, "value": n} for n in sorted(self.schemes)]

    # ---------- 给界面用 ----------

    def options(self) -> list[dict]:
        """给 form 的 select 字段直接用的选项。"""
        return [{"label": e.label, "value": e.id} for e in self.entries]

    def items(self, *, actions: list[dict] | None = None,
              selected_tag: str = "使用中") -> list[dict]:
        """给 list 面板直接用的行。`actions` 是按钮列表，每行挂同一组、只换 params。"""
        out = []
        for e in self.entries:
            row = {
                "label": e.label,
                "detail": e.id + (f" · {e.note}" if e.note else ""),
                "tag": selected_tag if e.id == self.selected else (
                    "手填" if e.source == MANUAL else "检测到"),
                "status": "ok" if e.id == self.selected else "",
            }
            if actions:
                row["actions"] = actions
                row["params"] = {"id": e.id}
            out.append(row)
        return out

    def current(self) -> str:
        """当前选中的 id；选中项被删了就退回第一条，并把这个结果写回去。"""
        if self.selected and self.find(self.selected):
            return self.selected
        self.selected = self.entries[0].id if self.entries else ""
        return self.selected

    # ---------- 持久化 ----------

    def to_dict(self) -> dict:
        return {
            "selected": self.current(),
            "entries": [e.as_dict() for e in self.entries],
            "schemes": {n: sc.as_dict() for n, sc in self.schemes.items()},
        }

    @classmethod
    def from_dict(cls, raw: dict | None) -> "Catalog":
        data = raw if isinstance(raw, dict) else {}
        entries = []
        for item in data.get("entries") or []:
            if not isinstance(item, dict) or not str(item.get("id") or "").strip():
                continue
            entries.append(Entry(
                id=str(item["id"]).strip(),
                name=str(item.get("name") or "").strip(),
                note=str(item.get("note") or "").strip(),
                source="manual" if item.get("source") == MANUAL else DETECTED,
            ))
        cat = cls(entries=entries, selected=str(data.get("selected") or "").strip())
        cat.current()
        # 旧文件没有 schemes；加了也不能让坏数据挡住启动
        raw_schemes = data.get("schemes")
        if isinstance(raw_schemes, dict):
            for name, item in raw_schemes.items():
                key = str(name or "").strip()
                if key and isinstance(item, dict):
                    cat.schemes[key] = Scheme.from_dict(key, item)
        return cat

    def load(self, path: str | Path) -> "Catalog":
        p = Path(path)
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    loaded = self.from_dict(raw)
                    self.entries = loaded.entries
                    self.selected = loaded.selected
                    self.schemes = loaded.schemes
            except Exception:
                # 清单是派生数据，坏了就当空的，不能挡住启动
                pass
        return self

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)


def detect(provider: str, api_url: str, *, api_key: str = "",
           timeout: float = 5) -> tuple[list[str], str]:
    """探一次模型列表，返回 (id 列表, 说明)。复用 llm.models，不重复解析逻辑。"""
    return llm.models(provider, api_url, api_key=api_key, timeout=float(timeout))


def probe(provider: str, api_url: str, model_id: str, *, api_key: str = "",
          prompt: str = "请只回复：OK", image_b64: str | None = None,
          media_type: str = "image/jpeg", system: str = "",
          timeout: float = 60, retries: int = 1) -> tuple[bool, str]:
    """拿一条短请求试跑某个模型。不抛异常，返回 (是否成功, 回答或原因)。

    默认不重试：试跑是给人看的，卡住时宁可早点报错，也不要静默等三轮。
    `image_b64` 是裸 base64；视觉模型要不要带图由调用方按自己的场景决定。
    """
    if not str(model_id or "").strip():
        return False, "没有选中模型"
    try:
        text = llm.chat(
            provider, api_url, model=str(model_id), prompt=prompt,
            image_b64=image_b64, media_type=media_type, api_key=api_key,
            system=system, max_tokens=64, timeout=float(timeout), retries=int(retries),
        )
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, (text.strip() or "(空回复)")[:400]
