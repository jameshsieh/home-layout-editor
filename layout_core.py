#!/usr/bin/env python3
"""iPhone Home Screen layout core (v2).

Reads the SpringBoard icon state (formatVersion 2, as returned by
pymobiledevice3 `springboard state get`) into an editable model, and builds
a new icon state in the SAME raw shape for `setIconState` writes.

Design rules learned from real-device-tested tools (see README):
- Round-trip the device's own raw dicts verbatim (widgets/custom entries,
  folder metadata) instead of translating to another format.
- A write cannot remove an app to the App Library: iOS puts omitted apps
  back on a new page. Apps staged in `library` are appended as a final
  page on apply; true removal must be done by long-press on the phone.
- Duplicate icons of one app are merged to their first placement.
- Folder pages hold at most 9 icons; larger pages are split on build.
- A home-screen page holds at most 24 icons (4x6 grid).

Model (JSON-serializable):
{
  "dock": [item, ...],            # max 4
  "pages": [[item, ...], ...],
  "library": [item, ...]          # staging area; appended as last page(s)
}
item:
  {"kind": "app", "id": "<bundle id>", "name": ..., "raw": {...}|"<id>"}
  {"kind": "webclip", "id": "<url>", "name": ..., "raw": {...}}
  {"kind": "folder", "name": ..., "pages": [[app/webclip, ...], ...],
   "raw": {...}}                  # raw = original folder dict (template)
  {"kind": "opaque", "name": ..., "raw": {...}}   # widgets & unknown
"""

import base64
import copy
import datetime
import json
import plistlib
from collections import Counter, OrderedDict

PAGE_MAX = 24
FOLDER_PAGE_MAX = 9
DOCK_MAX = 4
GRID_COLS = 4
GRID_ROWS = 6
def cell_span(it):
    """(cols, rows) an item occupies on the 4x6 page grid."""
    if it.get("kind") == "opaque":
        gs = (it.get("raw") or {}).get("gridSize")
        if gs == "medium":
            return (4, 2)
        if gs in ("large", "extraLarge"):
            return (4, 4)
        return (2, 2)  # small widget / stack
    return (1, 1)


def page_cells(items):
    """Grid cells a page's items occupy, widget spans included."""
    return sum(w * h for w, h in (cell_span(it) for it in items))


PAGE_CELL_CAP = 20  # At most 20 cells per page (rows 1-5), so the
# bottom row (row 6) stays empty and the wallpaper's bottom strip
# (family photo band) shows on every page without any manual
# dragging. iOS fills icons sequentially on write, so a 20-cell
# page automatically leaves row 6 clear.


def layout_page(items, max_cells=PAGE_CELL_CAP):
    """Lay items out sequentially on the 4x6 grid, capped at max_cells.

    Widgets (opaque) are placed first (first-fit, row-major), then
    every other item in order. At most max_cells grid cells are used
    (20 = rows 1-5), so row 6 stays empty for the wallpaper bottom
    strip; the rest overflow. Returns (page_items, overflow_items)
    with page_items in row-major order.
    """
    grid = [[None] * GRID_COLS for _ in range(GRID_ROWS)]

    def place(it):
        w, h = cell_span(it)
        for r in range(GRID_ROWS - h + 1):
            for c in range(GRID_COLS - w + 1):
                if all(grid[r + dr][c + dc] is None
                       for dr in range(h) for dc in range(w)):
                    for dr in range(h):
                        for dc in range(w):
                            grid[r + dr][c + dc] = it if (dr, dc) == (0, 0) \
                                else "covered"
                    return True
        return False

    overflow = []
    used_cells = 0
    ordered = [it for it in items if it.get("kind") == "opaque"] + \
              [it for it in items if it.get("kind") != "opaque"]
    for it in ordered:
        w, h = cell_span(it)
        if used_cells + w * h > max_cells:
            overflow.append(it)
            continue
        if place(it):
            used_cells += w * h
        else:
            overflow.append(it)

    out = []
    for r in range(GRID_ROWS):
        for c in range(GRID_COLS):
            cell = grid[r][c]
            if cell is not None and cell != "covered":
                out.append(cell)
    return out, overflow


# ---------- parsing icon state ----------

def _folder_pages_key(item):
    """Key in a raw folder dict that holds its pages (list of lists)."""
    if not isinstance(item, dict):
        return None
    if isinstance(item.get("iconLists"), list):
        return "iconLists"
    for k, v in item.items():
        if isinstance(v, list) and v and all(isinstance(p, list) for p in v):
            return k
    return None


def _contains_app_id(item):
    """True if a raw item (or its nested pages) holds an app/webclip id."""
    iid, _ = _item_id(item)
    if iid is not None:
        return True
    if isinstance(item, dict):
        key = _folder_pages_key(item)
        if key is not None:
            return any(_contains_app_id(sub)
                       for page in item.get(key) or []
                       for sub in page or [])
    return False


_WIDGET_LABELS = {
    "com.apple.Health.Sleep": "睡眠小工具",
    "com.apple.Batteries": "電池小工具",
    "com.apple.weather": "天氣小工具",
    "com.apple.mobileslideshow": "照片小工具",
    "com.apple.mobilecal": "行事曆小工具",
    "com.google.GoogleMobile": "Google 搜尋小工具",
}


def _widget_label(item):
    """Short human label for a widget/stack dict, for the editor UI.

    Kept short on purpose: long tile labels blow out the editor grid.
    The full element list stays in the raw dict for tooltips.
    """
    if item.get("elementType") == "appPredictions":
        return "Siri 建議"
    elements = item.get("elements") or []
    if elements:
        container = elements[0].get("containerBundleIdentifier") or ""
        first = _WIDGET_LABELS.get(container)
        if first is None:
            wid = elements[0].get("widgetIdentifier") or container
            first = wid.rsplit(".", 1)[-1] if wid else "小工具"
        return first + "堆疊" if len(elements) > 1 else first
    container = item.get("containerBundleIdentifier") or ""
    return _WIDGET_LABELS.get(container) or \
        (item.get("widgetIdentifier") or "小工具").rsplit(".", 1)[-1]


def enrich_names(model, installed):
    """Fill display names for apps whose raw dict had none.

    Some formatVersion-2 app dicts (iconType "app") carry no
    displayName; without this the editor shows raw bundle ids.
    `installed` maps bundle id -> display name.
    """
    if not installed:
        return model

    def walk(items):
        for it in items or []:
            if it.get("kind") == "folder":
                for pg in it.get("pages") or []:
                    walk(pg)
            elif it.get("kind") in ("app", "webclip"):
                iid = it.get("id")
                if iid in installed and (not it.get("name")
                                         or it.get("name") == iid):
                    it["name"] = installed[iid]

    walk(model.get("dock"))
    for pg in model.get("pages") or []:
        walk(pg)
    walk(model.get("library"))
    return model


def _is_widget_dict(item):
    """True for widget / Smart Stack dicts in formatVersion-2 state.

    Widgets carry iconType "custom" plus elements/gridSize (stacks) or
    a widgetIdentifier (single widgets). They must stay opaque: reading
    one as a folder empties it on write and the widget disappears.
    (Verified on device 2026-12-17: 睡眠/天氣 stacks were misread as
    empty folders and vanished on apply.)
    """
    if not isinstance(item, dict):
        return False
    if item.get("iconType") == "custom":
        return True
    return bool(item.get("widgetIdentifier")) or "elements" in item


def _is_folder_dict(item):
    """A dict is an editable folder only when it really is one.

    Real folders carry listType "folder". Widget stacks and plain apps
    can also carry an (empty) iconLists key plus iconType, so iconType
    "custom"/"app" dicts are never folders.
    """
    if not isinstance(item, dict):
        return False
    if _folder_pages_key(item) is None:
        return False
    list_type = item.get("listType")
    if list_type is not None:
        return list_type == "folder"
    if item.get("iconType"):
        return False
    # Legacy dicts without listType/iconType: folder only if the pages
    # actually hold apps (dicts or bare bundle-id strings, the
    # on-disk archive form).
    key = _folder_pages_key(item)
    return any(_item_id(sub)[0] is not None
               for page in item.get(key) or [] for sub in page or [])


def _item_id(item):
    if isinstance(item, dict):
        if item.get("webClipURL"):
            return item["webClipURL"], "webclip"
        if item.get("bundleIdentifier"):
            return item["bundleIdentifier"], "app"
        if item.get("displayIdentifier"):
            return item["displayIdentifier"], "app"
    if isinstance(item, str):
        return item, "app"
    return None, None


def _parse_item(item):
    if item is None or item is False:
        return None  # filler cells in format 1/3 grids
    if isinstance(item, dict) and _is_widget_dict(item):
        return {"kind": "opaque", "name": _widget_label(item),
                "raw": copy.deepcopy(item)}
    if isinstance(item, dict):
        pages_key = _folder_pages_key(item)
        if pages_key is not None and _is_folder_dict(item):
            pages = []
            for page in item.get(pages_key) or []:
                parsed = []
                for sub in page or []:
                    p = _parse_item(sub)
                    if p is not None:
                        parsed.append(p)
                pages.append(parsed)
            return {"kind": "folder",
                    "name": item.get("displayName") or "資料夾",
                    "pages": pages or [[]],
                    "raw": copy.deepcopy(item)}
    iid, kind = _item_id(item)
    if iid is not None:
        name = item.get("displayName") if isinstance(item, dict) else ""
        return {"kind": kind, "id": iid, "name": name or iid,
                "raw": copy.deepcopy(item)}
    if isinstance(item, dict):
        label = item.get("displayName") or item.get("iconType") or "小工具"
        return {"kind": "opaque", "name": str(label),
                "raw": copy.deepcopy(item)}
    return None


def parse_state(raw):
    """Accept formatVersion-2 list-of-lists or dict (buttonBar/iconLists).

    Filler cells (None/False) carry no layout meaning for sequential
    writes and are skipped.
    """
    if isinstance(raw, dict):
        dock_raw = raw.get("buttonBar") or []
        pages_raw = raw.get("iconLists") or []
    elif isinstance(raw, list):
        dock_raw = raw[0] if raw else []
        pages_raw = raw[1:] if len(raw) > 1 else []
    else:
        raise ValueError("無法辨識的 icon state 格式")

    def parse_list(items):
        out = []
        for it in items or []:
            p = _parse_item(it)
            if p is not None:
                out.append(p)
        return out

    pages = [parse_list(p) for p in pages_raw]
    return {"dock": parse_list(dock_raw), "pages": pages, "library": []}


# ---------- model -> raw icon state (for setIconState) ----------

def _raw_maps(fresh_raw):
    """id -> raw dict, and a folder template, from a freshly read state."""
    raw_by_id, folder_template = {}, None
    if fresh_raw is None:
        return raw_by_id, folder_template
    model = parse_state(fresh_raw)

    def walk(items):
        nonlocal folder_template
        for it in items:
            if it.get("kind") == "folder":
                if folder_template is None and isinstance(it.get("raw"), dict):
                    folder_template = it["raw"]
                for pg in it.get("pages") or []:
                    walk(pg)
            elif it.get("kind") in ("app", "webclip"):
                raw_by_id.setdefault(it["id"], it.get("raw"))

    walk(model["dock"])
    for pg in model["pages"]:
        walk(pg)
    return raw_by_id, folder_template


def _chunks(seq, n):
    return [seq[i:i + n] for i in range(0, len(seq), n)]


def build_raw_state(model, fresh_raw=None, merge_duplicates=True):
    """Build a formatVersion-2 icon state from the model.

    Returns (state, notes). Raw dicts from `fresh_raw` (the state just read
    from the phone) win over raw dicts carried in the model, so a layout
    edited against a stale snapshot still writes current device data.
    Restore passes merge_duplicates=False so a backup reproduces its
    duplicate icons faithfully.
    """
    raw_by_id, folder_template = _raw_maps(fresh_raw)
    notes = []
    seen = set()
    # Apps that live on a Focus page keep their copies elsewhere too:
    # iOS allows the same app on several pages, and the Focus page
    # copy must not merge away the everyday copy (or vice versa).
    focus_ids = set()
    for fi in model.get("focus_pages") or []:
        for it in (model.get("pages") or [])[fi]:
            if it.get("kind") in ("app", "webclip") and it.get("id"):
                focus_ids.add(it["id"])

    def item_raw(it):
        iid = it.get("id")
        if iid in raw_by_id and raw_by_id[iid] is not None:
            return copy.deepcopy(raw_by_id[iid])
        if it.get("raw") is not None:
            return copy.deepcopy(it["raw"])
        if it.get("kind") == "webclip":
            return {"webClipURL": iid, "displayName": it.get("name") or iid}
        return {"bundleIdentifier": iid, "displayName": it.get("name") or iid}

    def conv_items(items, where):
        out = []
        for it in items:
            kind = it.get("kind")
            if kind in ("app", "webclip"):
                iid = it.get("id")
                if (iid in seen and not it.get("dup_ok")
                        and iid not in focus_ids and merge_duplicates):
                    notes.append(
                        f"重複圖示合併：「{it.get('name') or iid}」在{where}的副本已移除，"
                        "只保留第一個位置")
                    continue
                seen.add(iid)
                out.append(item_raw(it))
            elif kind == "folder":
                out.append(folder_raw(it, where))
            elif kind == "opaque":
                if it.get("raw") is not None:
                    out.append(copy.deepcopy(it["raw"]))
                else:
                    notes.append(f"「{it.get('name')}」缺少原始資料，已略過")
        return out

    def folder_raw(folder, where):
        template = folder.get("raw") if isinstance(folder.get("raw"), dict) \
            else folder_template
        if template is not None:
            raw = copy.deepcopy(template)
        else:
            raw = {"displayName": folder.get("name") or "資料夾",
                   "iconLists": []}
        # Only write displayName when the device dict already had one, or
        # the user gave the folder a real name; never invent one for a
        # dict the phone did not name.
        if "displayName" in raw or (folder.get("name") and folder["name"] != "資料夾"):
            raw["displayName"] = folder.get("name") or "資料夾"
        pages_key = _folder_pages_key(raw) or "iconLists"
        flat_pages = []
        for page in folder.get("pages") or []:
            converted = []
            for sub in page:
                kind = sub.get("kind")
                if kind in ("app", "webclip"):
                    iid = sub.get("id")
                    if iid in seen and iid not in focus_ids and merge_duplicates:
                        notes.append(
                            f"重複圖示合併：「{sub.get('name') or iid}」在"
                            f"{where}／資料夾「{folder.get('name')}」的副本已移除，"
                            "只保留第一個位置")
                        continue
                    seen.add(iid)
                    converted.append(item_raw(sub))
                elif sub.get("raw") is not None:
                    # Widgets / nested structures we do not edit pass
                    # through byte-identical instead of being dropped.
                    converted.append(copy.deepcopy(sub["raw"]))
                else:
                    notes.append(f"「{sub.get('name')}」缺少原始資料，已略過")
            flat_pages.extend(_chunks(converted, FOLDER_PAGE_MAX))
        raw[pages_key] = flat_pages or [[]]
        return raw

    dock = conv_items(model.get("dock") or [], "Dock")
    pages = []
    for i, page in enumerate(model.get("pages") or []):
        converted = conv_items(page, f"第{i + 1}頁")
        if converted:
            pages.append(converted)
        elif page:
            notes.append(f"第{i + 1}頁套用後是空的，已移除該頁")

    library = model.get("library") or []
    if library:
        staged = conv_items(library, "暫存區")
        if staged:
            pages.extend(_chunks(staged, PAGE_MAX))
            notes.append(
                f"暫存區的 {len(staged)} 個 App 已放到最後一頁"
                "（iOS 無法用寫入把圖示移進 App 資料庫；要移除請在手機上長按圖示）")

    return [dock] + pages, notes


# ---------- validation & diff ----------

def _walk(items, where, acc):
    for it in items:
        if it.get("kind") in ("app", "webclip"):
            acc.append((it["id"], it.get("name") or it["id"], where))
        elif it.get("kind") == "folder":
            for pi, page in enumerate(it.get("pages") or []):
                _walk(page, f"{where}／資料夾「{it.get('name')}」第{pi + 1}頁", acc)


def placements(model):
    acc = []
    _walk(model.get("dock") or [], "Dock", acc)
    for i, page in enumerate(model.get("pages") or []):
        _walk(page, f"第{i + 1}頁", acc)
    _walk(model.get("library") or [], "暫存區（套用後最後一頁）", acc)
    return acc


def validate(model):
    problems, warnings = [], []
    dock = model.get("dock") or []
    if len(dock) > DOCK_MAX:
        problems.append(f"Dock 有 {len(dock)} 個項目，最多只能放 {DOCK_MAX} 個")

    counts = Counter(iid for iid, _, _ in placements(model))
    first_where = {}
    for iid, name, where in placements(model):
        first_where.setdefault(iid, (name, where))
    for iid, n in counts.items():
        if n > 1:
            name, where = first_where[iid]
            warnings.append(
                f"「{name}」有 {n} 個圖示副本，套用時只保留{where}的那個")

    def check_folders(items, where):
        for it in items:
            if it.get("kind") == "folder":
                total = sum(len(p) for p in it.get("pages") or [])
                if total == 0:
                    problems.append(f"{where}的資料夾「{it.get('name')}」是空的")
                for pi, page in enumerate(it.get("pages") or []):
                    if len(page) > FOLDER_PAGE_MAX:
                        warnings.append(
                            f"資料夾「{it.get('name')}」第{pi + 1}頁有 {len(page)} 個 App，"
                            f"套用時會自動拆成每頁 {FOLDER_PAGE_MAX} 個")
                    for sub in page:
                        if sub.get("kind") == "folder":
                            problems.append(f"資料夾「{it.get('name')}」裡不能再放資料夾")

    check_folders(dock, "Dock")
    for i, page in enumerate(model.get("pages") or []):
        cells = page_cells(page)
        if cells > PAGE_MAX:
            problems.append(
                f"第{i + 1}頁佔 {cells} 格，超過一頁上限 {PAGE_MAX} 格，"
                "請把多出的移到別頁或資料夾")
        elif cells > PAGE_CELL_CAP:
            warnings.append(
                f"第{i + 1}頁佔 {cells} 格，超過排版上限 {PAGE_CELL_CAP} 格，"
                "套用後圖示會排到最下排，桌布下方帶會被擋住")
        check_folders(page, f"第{i + 1}頁")
        for it in page:
            if it.get("kind") == "opaque":
                warnings.append(
                    f"第{i + 1}頁的「{it.get('name')}」是小工具類項目，"
                    "會原樣保留並以實際佔格排版")

    if model.get("library"):
        warnings.append(
            "暫存區的 App 套用時會放到最後一頁；iOS 無法用寫入把圖示移進 "
            "App 資料庫，要移除請在手機上長按圖示選「從主畫面移除」")
    return problems, warnings


def membership_problems(before_model, model):
    """Apps the model drops or invents, vs the phone's current layout."""
    before = {iid: name for iid, name, _ in placements(before_model)}
    after = {iid: name for iid, name, _ in placements(model)}
    problems = []
    missing = [before[i] for i in before if i not in after]
    unknown = [after[i] for i in after if i not in before]
    if missing:
        problems.append(
            "這些 App 沒有被放到任何位置，套用會被 iOS 放回新的一頁，"
            "請先把它們放進頁面、資料夾或暫存區：" + "、".join(missing))
    if unknown:
        problems.append(
            "這些 App 不在這支手機目前的版面裡（可能是手機版面已變動，"
            "請按「重新讀取手機」）：" + "、".join(unknown))
    return problems


def _widget_signature(it):
    """Stable identity for a widget/stack item across model edits."""
    raw = it.get("raw") if isinstance(it.get("raw"), dict) else {}
    did = raw.get("displayIdentifier")
    if did:
        return f"id:{did}"
    elements = raw.get("elements") or []
    el = ",".join(str(e.get("widgetIdentifier")
                      or e.get("containerBundleIdentifier") or "")
                  for e in elements if isinstance(e, dict))
    return f"name:{it.get('name') or ''}|{raw.get('gridSize') or ''}|{el}"


def widget_locations(model):
    """{signature: (name, page_index)} for widgets sitting directly on
    a page. Widgets inside folders or the Dock do not count: the editor
    cannot recreate a widget, so only its original page slot is safe."""
    out = {}
    for i, page in enumerate(model.get("pages") or []):
        for it in page:
            if it.get("kind") == "opaque":
                out.setdefault(_widget_signature(it),
                               (it.get("name") or "小工具", i))
    return out


def widget_guard_problems(before_model, model):
    """Block edits that move, drop, or shift a widget's page.

    Device-verified 2026-12-17 for the Sleep Focus page: written at its
    original position it is preserved, moved to another position iOS
    duplicates it, omitted iOS deletes it. The editor also cannot
    recreate any widget it drops. Apps on a widget page may still be
    added, removed, or reordered; only the widget's page slot is
    protected. To change a widget's page, do it on the phone, then
    re-read the layout here.
    """
    before = widget_locations(before_model)
    after = widget_locations(model)
    problems = []
    for sig, (name, page_idx) in before.items():
        if sig not in after:
            problems.append(
                f"第{page_idx + 1}頁的小工具「{name}」不見了（被移出原頁、"
                "放進資料夾，或該頁被刪除）：編輯器無法重建小工具，"
                "專注頁省略寫入會被 iOS 刪除。請把小工具留在原頁；"
                "要在手機上調整小工具位置，再按「重新讀取手機」。")
        elif after[sig][1] != page_idx:
            problems.append(
                f"小工具「{name}」從第{page_idx + 1}頁移到"
                f"第{after[sig][1] + 1}頁（或因刪頁讓它移位）："
                "專注頁移位寫入會被 iOS 複製。請把小工具留在原頁；"
                "要在手機上調整小工具位置，再按「重新讀取手機」。")
    for sig, (name, page_idx) in after.items():
        if sig not in before:
            problems.append(
                f"第{page_idx + 1}頁的小工具「{name}」不在手機目前的版面裡"
                "（可能是手機版面已變動，請按「重新讀取手機」）")
    return problems


def classify_problems(before_model, model):
    """Split validation problems into blocking vs pre-existing.

    A problem the phone's own layout already has (unchanged by this
    edit) must not block an unrelated move; only problems the edit
    introduces or worsens block apply. Worsening changes the problem
    text (e.g. a page count grows), so set difference catches it.
    Returns (blocking, preexisting).
    """
    before_problems, _ = validate(before_model)
    problems, _ = validate(model)
    before_set = set(before_problems)
    blocking = [p for p in problems if p not in before_set]
    preexisting = [p for p in problems if p in before_set]
    return blocking, preexisting


def structure_summary(model):
    """Compact per-page structure lines for server.log diagnostics."""
    lines = []

    def describe(items):
        kinds = Counter(it.get("kind") for it in items)
        parts = [f"{k}×{n}" for k, n in sorted(kinds.items())]
        folders = []
        for it in items:
            if it.get("kind") == "folder":
                total = sum(len(p) for p in it.get("pages") or [])
                lt = (it.get("raw") or {}).get("listType") \
                    if isinstance(it.get("raw"), dict) else None
                folders.append(f"「{it.get('name')}」({total}項"
                               + (f",listType={lt}" if lt else "") + ")")
            elif it.get("kind") == "opaque":
                raw = it.get("raw") if isinstance(it.get("raw"), dict) else {}
                folders.append(f"opaque「{it.get('name')}」"
                               f"(iconType={raw.get('iconType')},"
                               f"listType={raw.get('listType')})")
        return "、".join(parts) + ("；" + "、".join(folders) if folders else "")

    lines.append(f"Dock: {describe(model.get('dock') or [])}")
    for i, page in enumerate(model.get("pages") or []):
        lines.append(f"第{i + 1}頁({len(page)}項): {describe(page)}")
    return lines


def diff_models(before, after):
    """Human-readable change lines between two models (duplicate-aware)."""
    def first_map(m):
        out = {}
        for iid, name, where in placements(m):
            out.setdefault(iid, (name, where))
        return out

    b, a = first_map(before), first_map(after)
    b_counts = Counter(iid for iid, _, _ in placements(before))
    a_counts = Counter(iid for iid, _, _ in placements(after))
    lines = []
    for iid, (name, where) in a.items():
        if iid not in b:
            lines.append(f"新增到主畫面：「{name}」→ {where}")
        elif b[iid][1] != where:
            lines.append(f"移動：「{name}」{b[iid][1]} → {where}")
        if b_counts.get(iid, 0) != a_counts.get(iid, 0) and iid in b:
            lines.append(
                f"圖示副本數：「{name}」{b_counts[iid]} 個 → {a_counts[iid]} 個")
    for iid, (name, where) in b.items():
        if iid not in a:
            lines.append(f"移出主畫面：「{name}」（原在 {where}）")
    return lines



def focus_widget_ids(model):
    """displayIdentifiers of widgets on pages with 2+ widgets.

    Such pages are Focus-mode pages; iOS preserves them across
    setIconState writes and duplicates them when a written state also
    carries them, so writes must exclude them (device-verified
    2026-12-17)."""
    ids = set()
    for p in model.get("pages") or []:
        ops = [it for it in p if it.get("kind") == "opaque"]
        if len(ops) >= 2:
            for it in ops:
                d = (it.get("raw") or {}).get("displayIdentifier")
                if d:
                    ids.add(d)
    return ids


def mark_focus_pages(model, fwids):
    """Set model["focus_pages"] to pages carrying 2+ focus widgets."""
    pages = []
    for i, p in enumerate(model.get("pages") or []):
        hits = sum(1 for it in p if it.get("kind") == "opaque"
                   and (it.get("raw") or {}).get("displayIdentifier")
                   in fwids)
        if hits >= 2:
            pages.append(i)
    model["focus_pages"] = pages
    return pages


def focus_app_ids(model):
    ids = set()
    for i in model.get("focus_pages") or []:
        for it in model["pages"][i]:
            if it.get("kind") in ("app", "webclip") and it.get("id"):
                ids.add(it["id"])
    return ids


def gather_offscreen(model, installed):
    """Place installed apps that are not on the home screen into the
    Dock trash folder (default 「少少用」) instead of letting iOS
    scatter them across pages on write. `installed` maps id -> name.
    Returns (new_model, gathered_names)."""
    import copy as _copy
    m = _copy.deepcopy(model)
    placed = {iid for iid, _, _ in placements(m)}
    extras = [(iid, name) for iid, name in installed.items()
              if iid not in placed and not iid.startswith("http")]
    if not extras:
        return m, []
    folder = None
    for it in m.get("dock") or []:
        if it.get("kind") == "folder" and it.get("name") == "少少用":
            folder = it
            break
    if folder is None:
        for it in m.get("dock") or []:
            if it.get("kind") == "folder":
                folder = it
                break
    if folder is None:
        folder = {"kind": "folder", "name": "少少用", "pages": [[]]}
        if len(m.get("dock") or []) < DOCK_MAX:
            m.setdefault("dock", []).append(folder)
        else:
            if not m.get("pages"):
                m["pages"] = [[]]
            m["pages"][-1].append(folder)
    if not folder.get("pages"):
        folder["pages"] = [[]]
    gathered = []
    for iid, name in extras:
        item = {"kind": "app", "id": iid, "name": name}
        last = folder["pages"][-1]
        if len(last) >= FOLDER_PAGE_MAX:
            folder["pages"].append([item])
        else:
            last.append(item)
        gathered.append(name)
    return m, gathered


def summarize(model):
    folders = 0

    def count_folders(items):
        nonlocal folders
        for it in items:
            if it.get("kind") == "folder":
                folders += 1

    count_folders(model.get("dock") or [])
    for page in model.get("pages") or []:
        count_folders(page)
    counts = Counter(iid for iid, _, _ in placements(model))
    return {"pages": len(model.get("pages") or []),
            "dock_items": len(model.get("dock") or []),
            "apps": len(counts),
            "icons": sum(counts.values()),
            "folders": folders,
            "duplicates": sum(1 for n in counts.values() if n > 1),
            "library": len(model.get("library") or [])}


# ---------- JSON-safe encoding for plist-typed values (v2.1) ----------
# SpringBoard icon-state dicts can carry plist types JSON cannot represent
# (datetime, bytes, UID). Encode them with explicit tags so the model can
# travel to the browser and back without losing the raw values; backups
# additionally keep the raw state as a binary plist (see server.py).

def json_encode(obj):
    if isinstance(obj, datetime.datetime):
        return {"__plist_type__": "datetime", "value": obj.isoformat()}
    if isinstance(obj, datetime.date):
        return {"__plist_type__": "date", "value": obj.isoformat()}
    if isinstance(obj, (bytes, bytearray)):
        return {"__plist_type__": "bytes",
                "value": base64.b64encode(bytes(obj)).decode("ascii")}
    if isinstance(obj, plistlib.UID):
        return {"__plist_type__": "uid", "value": int(obj)}
    if isinstance(obj, dict):
        return {str(k): json_encode(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_encode(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return [json_encode(v) for v in sorted(obj, key=repr)]
    return obj


def json_decode(obj):
    if isinstance(obj, dict):
        tag = obj.get("__plist_type__")
        if tag == "datetime":
            return datetime.datetime.fromisoformat(obj["value"])
        if tag == "date":
            return datetime.date.fromisoformat(obj["value"])
        if tag == "bytes":
            return base64.b64decode(obj["value"])
        if tag == "uid":
            return plistlib.UID(int(obj["value"]))
        return {k: json_decode(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [json_decode(v) for v in obj]
    return obj


# ---------- categorization (v2.1) ----------

CATEGORIES = OrderedDict([
    ("daily", "每天"),
    ("ai", "AI"),
    ("dev", "開發/IT"),
    ("finance", "財務"),
    ("golf", "高爾夫"),
    ("game", "遊戲"),
    ("autohome", "汽車房屋"),
    ("life", "生活服務"),
    ("reading", "閱讀"),
    ("music", "音樂娛樂"),
    ("photo", "照片影音"),
    ("social", "通訊社交"),
    ("shopping", "網路購物"),
    ("travel", "交通旅遊"),
    ("food", "外賣美食"),
    ("health", "健康"),
    ("weather", "天氣"),
    ("telecom", "電信"),
    ("apple", "Apple"),
    ("browser", "瀏覽器"),
    ("tools", "附加工具"),
    ("other", "待整理"),
])

# (category, name keywords, bundle-id fragments); first match wins.
_CATEGORY_RULES = [
    ("ai", ["claude", "gemini", "chatgpt", "grok", "copilot", "perplexity",
            "deepseek", "豆包", "文心", "通義", "kimi", "ai助手"],
     ["anthropic", "openai", "xai", "perplexity", "deepseek"]),
    ("browser", ["chrome", "edge", "safari", "firefox", "瀏覽器", "arc",
                 "brave", "opera", "duckduckgo"],
     ["google.chrome", "microsoft.edgemobile", "mobilesafari", "firefox"]),
    ("finance", ["銀行", "bank", "支付", "pay", "錢包", "wallet", "證券",
                 "股票", "基金", "幣安", "binance", "nexo", "crypto",
                 "比特幣", "記帳", "moneybook", "生財", "發票", "悠遊付",
                 "街口", "linepay", "line pay", "富邦", "國泰", "玉山",
                 "中信", "台新", "永豐", "兆豐", "郵局", "保險", "外匯",
                 "匯率", "理財", "投資", "券商", "期貨", "永豐金", "hsbc",
                 "星展", "card+", "信用卡", "currenzy", "currency",
                 "wowpass", "portfolio", "dream card", "匯豐"],
     ["bank", "wallet", "binance", "nexo", "crypto", "pay", "finance",
      "stock", "securities"]),
    ("golf", ["高爾夫", "golf", "揮記", "球道", "果嶺", "推桿"], ["golf"]),
    ("game", ["遊戲", "game", "狙擊", "狩獵", "ibomber", "critical strike",
              "mysteryhike", "shoot out", "find the cat", "賽車", "格鬥",
              "射擊", "益智", "消消", "棋牌", "麻將"],
     ["game", "ibomber", "findthecats", "mysteryhike", "criticalstrike"]),
    ("reading", ["書", "閱讀", "read", "圖書館", "kindle", "kobo",
                 "hamibook", "readmoo", "mooink", "新聞", "news", "雜誌",
                 "小說", "漫畫", "comic", "字典", "辭典", "辭典", "百科",
                 "penana", "方格子", "vocus", "obsidian", "筆記", "備忘錄",
                 "notion", "evernote", "bear", "goodnotes", "notability",
                 "阅读", "商周", "day one", "日記本", "小浣熊"],
     ["kindle", "kobo", "readmoo", "hamibook", "obsidian", "notion",
      "evernote"]),
    ("music", ["音樂", "music", "spotify", "youtube", "netflix", "影音",
               "podcast", "廣播", "radio", "kkbox", "apple tv", "disney",
               "hbo", "愛奇藝", "bilibili", "嗶哩", "抖音", "tiktok",
               "娛樂", "himalaya", "soundhound", "有聲", "音頻", "聽書"],
     ["spotify", "youtube", "netflix", "kkbox", "tiktok", "bilibili"]),
    ("photo", ["照片", "photo", "相機", "camera", "修圖", "剪輯", "影片",
               "video", "lightroom", "snapseed", "vsco", "美圖", "picwish",
               "senplayer", "lemontv", "播放器", "markup", "標註"],
     ["camera", "photos", "lightroom", "snapseed", "picwish"]),
    ("social", ["line", "微信", "wechat", "whatsapp", "telegram", "signal",
                "messenger", "facebook", "instagram", "threads", "twitter",
                "訊息", "messages", "郵件", "mail", "gmail", "outlook",
                "qq", "微博", "小紅書", "discord", "slack", "chat", "dcard",
                "reddit", "pinterest", "mobile01", "teams", "meet",
                "hushed", "論壇", "社群"],
     ["naver.line", "tencent.xin", "whatsapp", "telegram", "facebook",
      "instagram", "google.gm", "mobilesms", "tweetie", "dcard",
      "reddit", "pinterest", "teams", "tachyon", "mobile01"]),
    ("shopping", ["購物", "shop", "蝦皮", "shopee", "momo", "pchome",
                  "amazon", "淘寶", "京東", "costco", "好市多", "全聯",
                  "家樂福", "market", "商城", "ebay", "yahoo購物", "露天",
                  "博客來", "pinkoi", "百貨", "高島屋", "uniopen", "trendy",
                  "ecwid", "免稅", "outlet"],
     ["shopee", "momo", "pchome", "amazon", "taobao", "costco", "pinkoi",
      "360buy", "ecwid"]),
    ("autohome", ["8891", "中古車", "591", "房屋", "zillow", "アットホーム",
                  "uspace", "停車", "車位", "租屋", "買房", "房地產", "二手車"],
     ["car8891", "house591", "zillow", "uspace", "athome"]),
    ("travel", ["地圖", "maps", "導航", "交通", "旅遊", "travel", "航班",
                "flight", "飯店", "hotel", "booking", "agoda", "airbnb",
                "高鐵", "台鐵", "捷運", "公車", "計程車", "uber", "suica",
                "ez way", "ezway", "volvo", "汽車", "加油", "klook", "airalo",
                "saily", "trifa", "ana mileage", "全日空", "grab", "relux",
                "visit japan", "レンタカー", "たびらい", "myair", "去趣",
                "租車", "機票", "esim", "里程"],
     ["maps", "uber", "booking", "agoda", "airbnb", "suica", "klook",
      "airalo", "saily", "grab", "relux", "trifa"]),
    ("food", ["外賣", "外送", "美食", "food", "ubereats", "foodpanda",
              "餐廳", "食譜", "咖啡", "星巴克", "starbucks", "麥當勞", "ieat",
              "生鮮", "蔬果", "超市", "便利商店", "超商", "當令"],
     ["ubereats", "foodpanda", "starbucks"]),
    ("health", ["健康", "health", "血壓", "運動", "fitness", "步數",
                "睡眠", "sleep", "醫療", "藥", "健保", "體重", "跑步",
                "strava", "nike", "garmin", "heartwatch", "就醫", "榮總",
                "醫院", "診所", "掛號", "心率"],
     ["health", "fitness", "strava", "garmin", "heartwatch", "vghtpe"]),
    ("life", ["台北通", "監理", "警政", "報案", "社區", "交管", "egov",
              "政府", "市政", "易喂", "寵物", "110", "戶政", "地政", "稅務",
              "健保快易通", "垃圾", "回收"],
     ["taipeipass", "egov", "tmri"]),
    ("weather", ["天氣", "weather", "氣象", "農曆", "日曆", "行事曆",
                 "calendar", "時鐘", "clock", "鬧鐘"],
     ["weather", "calendar", "clock"]),
    ("telecom", ["電信", "中華電信", "台灣大哥大", "遠傳", "亞太", "台哥大",
                 "cht", "fet", "sim", "中国移动", "中國移動", "寬頻", "凱擘",
                 "有線電視", "門號"],
     ["cht", "fetnet", "taiwanmobile"]),
    ("dev", ["developer", "開發", "程式", "code", "github", "gitlab",
             "tailscale", "backblaze", "hosting", "server", "主機",
             "terminal", "ssh", "vpn", "docker", "portainer", "data jar",
             "捷徑", "shortcuts", "testflight", "xcode", "認證",
             "authenticator", "1password", "密碼", "sandbox", "api",
             "trello", "jira", "todoist", "ticktick", "待辦", "任務",
             "路由器", "shadowsocks", "clash", "uptime", "tawk", "監控",
             "proxy", "代理"],
     ["github", "tailscale", "backblaze", "1password", "authenticator",
      "trello", "todoist", "ticktick", "shadowsocks", "clash", "uptime"]),
    ("apple", ["app store", "設定", "settings", "find my", "尋找", "icloud",
               "apple", "wallet錢包", "捷徑", "檔案", "files"],
     ["com.apple."]),
    ("daily", ["電話", "phone", "相機", "時鐘", "計算機", "calculator",
               "新增日記", "日記", "diary"],
     ["mobilephone", "calculator"]),
    ("tools", ["工具", "掃描", "scan", "翻譯", "translate", "translator", "錄音",
               "voice", "計算", "量測", "手電筒", "qr", "條碼", "測速",
               "附加", "輸入法", "irime", "label", "標籤", "screenshot",
               "截圖", "acrobat", "pdf", "epson", "hp", "watch faces",
               "iscreen", "utaggo", "unlox", "highlighter", "螢幕", "桌布",
               "小工具", "widget", "印表機", "列印"],
     ["scanner", "translate", "calculator", "irime", "acrobat", "epson",
      "iscreen", "utaggo"]),
]


def categorize(item):
    """Best-guess category key for an app/webclip item (name + bundle id)."""
    name = (item.get("name") or "").lower()
    iid = (item.get("id") or "").lower()
    # Exact overrides for names that substring rules misread:
    # "TestFlight" contains travel's "flight" but is Apple's beta-testing
    # tool; "Threads" contains reading's "read" but is a social app.
    if name == "testflight" or "testflight" in iid:
        return "dev"
    if name == "threads":
        return "social"
    for cat, name_keys, id_keys in _CATEGORY_RULES:
        if any(k in name for k in name_keys):
            return cat
        if any(k in iid for k in id_keys):
            return cat
    return "other"


# ---------- inventory (v2.1) ----------

def inventory(model):
    """Per-page and per-folder counts, duplicates, and category tallies."""
    pages = []
    for i, page in enumerate(model.get("pages") or []):
        apps = folders = opaque = 0
        folder_names = []
        for it in page:
            if it.get("kind") == "folder":
                folders += 1
                folder_names.append(it.get("name"))
            elif it.get("kind") == "opaque":
                opaque += 1
            else:
                apps += 1
        pages.append({"page": i + 1, "items": len(page), "apps": apps,
                      "folders": folders, "folder_names": folder_names,
                      "opaque": opaque})

    folder_rows = []

    def walk_folders(items, where):
        for it in items:
            if it.get("kind") == "folder":
                total = sum(len(p) for p in it.get("pages") or [])
                folder_rows.append({"name": it.get("name"), "where": where,
                                    "apps": total,
                                    "pages": len(it.get("pages") or [])})

    walk_folders(model.get("dock") or [], "Dock")
    for i, page in enumerate(model.get("pages") or []):
        walk_folders(page, f"第{i + 1}頁")

    where_by_id = {}
    for iid, name, where in placements(model):
        where_by_id.setdefault(iid, {"name": name, "places": []})
        where_by_id[iid]["places"].append(where)
    duplicates = [{"name": v["name"], "id": k, "places": v["places"]}
                  for k, v in where_by_id.items() if len(v["places"]) > 1]

    cat_counts = Counter()
    rows = []
    for iid, name, where in placements(model):
        rows.append({"name": name, "id": iid, "where": where})
    seen = set()
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        cat_counts[categorize({"name": r["name"], "id": r["id"]})] += 1

    return {"summary": summarize(model), "pages": pages,
            "folders": folder_rows, "duplicates": duplicates,
            "categories": [{"key": k, "label": CATEGORIES[k],
                            "apps": cat_counts.get(k, 0)}
                           for k in CATEGORIES if cat_counts.get(k)],
            "rows": rows}


# ---------- 12-page consolidation plan (v2.1) ----------

_DAILY_SEQ = ["訊息", "Gmail", "行事曆", "TickTick", "Google Maps",
              "LINEPay", "記錄血壓", "VOLVO", "生財日記", "新增日記",
              "Muse", "Claude", "Obsidian", "備忘錄", "設定", "App Store",
              "1Password", "照片"]
_WORK_SEQ = ["Developer", "Data Jar", "Tailscale", "Backblaze", "Sandbox",
             "幣安", "Nexo", "Moneybook", "揮記", "球道筆記", "HamiBook",
             "Readify AI", "臺北市立圖", "Chat", "時鐘", "Chrome", "Safari"]
_AI_SEQ = ["Claude Duet", "Gemini", "Grok Bot"]
_STOW_NAMES = ["Edge"]  # rarely used; exact "Google" app handled separately


def plan12(model, visible_pages=None):
    """Draft layout consolidating many pages (incl. hidden ones) into a few.

    Returns (new_model, report). Every app id is placed exactly once
    (duplicates merge to their highest-priority placement: Dock, then
    visible pages in order, then hidden pages). Existing folders stay
    intact. Hidden-page loose apps are grouped into category folders on
    folder-wall pages, on the assumption that a write may un-hide pages,
    so the result must read well with every page visible.
    """
    pages = model.get("pages") or []
    n = len(pages)
    if visible_pages is None:
        visible = [1, 2, 3] if n == 12 else list(range(n))
    else:
        visible = sorted({i for i in visible_pages if 0 <= i < n})
    visible_set = set(visible)
    hidden = [i for i in range(n) if i not in visible_set]

    # Focus pages: a hidden page carrying two or more widgets is almost
    # certainly a Focus-mode page (e.g. a Sleep page), not overflow.
    # Keep it as its own page at the end of the draft instead of
    # dissolving it into the folder wall. The Focus binding itself
    # cannot survive a write; the user re-binds it in Settings.
    focus_pages = [i for i in hidden
                   if sum(1 for it in pages[i]
                          if it.get("kind") == "opaque") >= 2]
    focus_set = set(focus_pages)

    # Priority-ordered collection: Dock, visible pages, hidden pages, staging.
    apps_by_name, folders_by_name = {}, {}
    opaques_visible, opaques_hidden = [], []
    dock_folder = None

    def collect(items, from_hidden):
        for it in items:
            if it.get("kind") == "folder":
                folders_by_name.setdefault(it.get("name"), it)
                for pg in it.get("pages") or []:
                    collect(pg, from_hidden)
            elif it.get("kind") == "opaque":
                (opaques_hidden if from_hidden else opaques_visible).append(it)
            elif it.get("id") and it["id"] not in _seen_ids:
                _seen_ids.add(it["id"])
                apps_by_name.setdefault(it.get("name"), it)

    _seen_ids = set()
    collect(model.get("dock") or [], False)
    for i in visible:
        collect(pages[i], False)
    for i in hidden:
        if i in focus_set:
            continue  # focus-page items stay on their page (built below)
        collect(pages[i], True)
    collect(model.get("library") or [], True)
    for it in model.get("dock") or []:
        if it.get("kind") == "folder":
            dock_folder = it
            break

    placed = set()
    used_folders = set()

    def take(name):
        a = apps_by_name.get(name)
        if a is None:
            for nm, cand in apps_by_name.items():
                if nm and nm.startswith(name):
                    a = cand
                    break
        if a is not None and a["id"] not in placed:
            placed.add(a["id"])
            return a
        return None

    def take_exact(name):
        a = apps_by_name.get(name)
        if a is not None and a["id"] not in placed:
            placed.add(a["id"])
            return a
        return None

    def take_folder(name):
        f = folders_by_name.get(name)
        if f is not None and id(f) not in used_folders:
            used_folders.add(id(f))
            for pg in f.get("pages") or []:
                for a in pg:
                    if a.get("id"):
                        placed.add(a["id"])
            return f
        return None

    def seq(names):
        return [x for x in (take(nm) for nm in names) if x is not None]

    def make_folder(name, apps, template=None):
        apps = [a for a in apps if a is not None]
        if not apps:
            return None
        folder = {"kind": "folder", "name": name,
                  "pages": _chunks(apps, FOLDER_PAGE_MAX)}
        if template is not None and isinstance(template.get("raw"), dict):
            folder["raw"] = copy.deepcopy(template["raw"])
        return folder

    # Dock: preserved as-is (phone/LINE/WeChat + user's own folder).
    dock = []
    for it in model.get("dock") or []:
        if it.get("kind") == "folder":
            if id(it) not in used_folders:
                used_folders.add(id(it))
                for pg in it.get("pages") or []:
                    for a in pg:
                        if a.get("id"):
                            placed.add(a["id"])
                dock.append(it)
        elif it.get("id") and it["id"] not in placed:
            placed.add(it["id"])
            dock.append(it)
        elif it.get("kind") == "opaque":
            dock.append(it)

    # Page A: 每天 (visible widgets + curated daily apps).
    # Siri Suggestions (appPredictions) always belongs on the first
    # page, even if its source page counts as hidden: the user reads
    # it as a home-page fixture. Other widgets keep their grouping.
    def _is_suggestions(it):
        return (it.get("raw") or {}).get("elementType") == "appPredictions"

    suggestions = [it for it in opaques_visible + opaques_hidden
                   if _is_suggestions(it)]
    opaques_visible = suggestions + [it for it in opaques_visible
                                     if not _is_suggestions(it)]
    opaques_hidden = [it for it in opaques_hidden
                      if not _is_suggestions(it)]

    page_a = list(opaques_visible) + seq(_DAILY_SEQ)

    # Page B: 工作與興趣.
    ai_folder = make_folder("AI", seq(_AI_SEQ))
    music_a, music_b = take_folder("娛樂/音樂"), take_folder("音樂")
    music_folder = None
    if music_a or music_b:
        m_apps = []
        for f in (music_a, music_b):
            if f:
                m_apps.extend(a for pg in f.get("pages") or [] for a in pg)
        music_folder = make_folder("音樂娛樂", m_apps,
                                   template=music_a or music_b)
    page_b = [x for x in [ai_folder] + seq(_WORK_SEQ) +
              [take_folder("Hosting"), take_folder("認證"), take_folder("財經"),
               music_folder, take_folder("Google")] if x is not None]

    # Stow rarely used browsers into the Dock folder when there is one.
    stow = [x for x in (take(nm) for nm in _STOW_NAMES) if x is not None]
    google_app = take_exact("Google")
    if google_app is not None:
        stow.append(google_app)
    stow_folder = None
    if stow:
        if dock_folder is not None:
            flat = [a for pg in dock_folder.get("pages") or [] for a in pg]
            flat.extend(stow)
            dock_folder["pages"] = _chunks(flat, FOLDER_PAGE_MAX)
        else:
            stow_folder = make_folder("待整理", stow)

    # Folder wall: every remaining existing folder stays intact.
    # Empty folders are dropped (they hold no apps; the user's layout
    # had several). Category folders merge into a same-name existing
    # folder instead of creating a duplicate (user decision 2026-12-17).
    wall_items = []
    if stow_folder is not None:
        wall_items.append(stow_folder)
    dropped_empty_folders = 0
    for name, f in folders_by_name.items():
        if id(f) not in used_folders:
            used_folders.add(id(f))
            total = sum(len(pg) for pg in f.get("pages") or [])
            if total == 0:
                dropped_empty_folders += 1
                continue
            for pg in f.get("pages") or []:
                for a in pg:
                    if a.get("id"):
                        placed.add(a["id"])
            wall_items.append(f)

    # Registry of folders already placed, for same-name merging.
    placed_folders = {}

    def register_folder(f):
        if f is not None and f.get("kind") == "folder":
            placed_folders.setdefault(f.get("name"), f)

    for f in [dock_folder, ai_folder, music_folder, stow_folder]:
        register_folder(f)
    for f in page_b:
        register_folder(f)
    for f in wall_items:
        register_folder(f)

    _CAT_ALIASES = {"財務": "財經", "交通旅遊": "交通/旅遊",
                    "天氣": "天氣/農曆", "電信": "電信公司",
                    "外賣美食": "外賣", "遊戲": "游戏"}

    def merge_into(folder, apps):
        flat = [a for pg in folder.get("pages") or [] for a in pg]
        seen = {a.get("id") for a in flat if a.get("id")}
        for a in apps:
            if a.get("id") not in seen:
                flat.append(a)
                seen.add(a.get("id"))
        folder["pages"] = _chunks(flat, FOLDER_PAGE_MAX)

    # Remaining loose apps -> category folders on the wall, merging
    # into a same-name (or aliased) folder when one already exists.
    leftovers = [a for a in apps_by_name.values() if a["id"] not in placed]
    by_cat = OrderedDict()
    for a in leftovers:
        by_cat.setdefault(categorize(a), []).append(a)
    cat_report = {}
    for cat, apps in by_cat.items():
        label = CATEGORIES[cat]
        target = placed_folders.get(label) or \
            placed_folders.get(_CAT_ALIASES.get(label, ""))
        if target is not None:
            merge_into(target, apps)
            cat_report[target.get("name")] = \
                cat_report.get(target.get("name"), 0) + len(apps)
        else:
            folder = make_folder(label, apps)
            if folder is None:
                continue
            wall_items.append(folder)
            register_folder(folder)
            cat_report[label] = len(apps)
        for a in apps:
            placed.add(a["id"])

    # Hidden-page widgets cannot live in folders: put them on the wall.
    wall_items = list(opaques_hidden) + wall_items
    wall_pages = _chunks(wall_items, PAGE_MAX) if wall_items else []

    new_pages = [page_a, page_b] + wall_pages
    new_pages = [p for p in new_pages if p]

    # An app placed loose on a curated page must not also stay inside a
    # folder (e.g. Chrome loose and in the Google folder): the write
    # would merge the copies unpredictably. Loose placement wins;
    # folder copies are removed, folders left empty are dropped.
    loose_ids = set()
    for p in new_pages:
        for it in p:
            if it.get("kind") in ("app", "webclip") and it.get("id"):
                loose_ids.add(it["id"])
    deduped_pages = []
    for p in new_pages:
        new_p = []
        for it in p:
            if it.get("kind") == "folder":
                kept = []
                for pg in it.get("pages") or []:
                    kept.append([a for a in pg
                                 if a.get("id") not in loose_ids])
                kept = [pg for pg in kept if pg]
                if not kept:
                    continue
                it = dict(it, pages=kept)
            new_p.append(it)
        deduped_pages.append(new_p)
    new_pages = deduped_pages

    # Cap every resulting page at 20 cells (rows 1-5) so row 6
    # stays empty and the wallpaper bottom strip shows; overflow
    # carries forward to the next page.
    capped_pages, carry = [], []
    for p in new_pages:
        laid, carry = layout_page(carry + p)
        capped_pages.append(laid)
    while carry:
        laid, carry = layout_page(carry)
        capped_pages.append(laid)
    new_pages = [p for p in capped_pages if p]

    # Focus pages keep their original arrangement AND their original
    # position in the written state. Device evidence 2026-12-17:
    # writing the Focus page at a different position duplicates it;
    # omitting it drops it (iOS does not preserve it); writing it at
    # its original position (small test 12:36) keeps it intact with
    # no duplication. Apps that also live elsewhere stay as allowed
    # duplicates on the focus page.
    focus_draft_pages = []
    for i in focus_pages:
        fpage = []
        for it in pages[i]:
            item = copy.deepcopy(it)
            if item.get("kind") in ("app", "webclip"):
                item["dup_ok"] = True
                _seen_ids.add(item["id"])
            fpage.append(item)
        if fpage:
            at = min(i, len(new_pages))
            new_pages.insert(at, fpage)
            focus_draft_pages.append(at)

    # Flatten any folder nested inside a folder (iOS does not allow
    # it; the user's 游戏 folder has one): nested apps become direct
    # members of the parent folder.
    def flatten_folder(f):
        flat = []
        for pg in f.get("pages") or []:
            for a in pg:
                if a.get("kind") == "folder":
                    flat.extend(x for spg in a.get("pages") or [] for x in spg
                                if x.get("kind") != "folder")
                else:
                    flat.append(a)
        f["pages"] = _chunks(flat, FOLDER_PAGE_MAX)
        return f

    for it in dock:
        if it.get("kind") == "folder":
            flatten_folder(it)
    for p in new_pages:
        for it in p:
            if it.get("kind") == "folder":
                flatten_folder(it)

    new_model = {"dock": dock, "pages": new_pages, "library": [],
                 "focus_pages": focus_draft_pages}

    before_ids = {iid for iid, _, _ in placements(model)}
    after_ids = {iid for iid, _, _ in placements(new_model)}
    report = {
        "pages_before": n, "pages_after": len(new_pages),
        "visible_pages": [i + 1 for i in visible],
        "hidden_pages": [i + 1 for i in hidden],
        "apps_before": len(before_ids), "apps_after": len(after_ids),
        "missing": sorted(before_ids - after_ids),
        "invented": sorted(after_ids - before_ids),
        "category_folders": cat_report,
        "wall_folders": sum(1 for p in wall_pages for it in p
                            if it.get("kind") == "folder"),
        "hidden_widgets_moved": len(opaques_hidden),
        "widget_placements": [
            {"name": it.get("name"), "page": pi + 1}
            for pi, p in enumerate(new_pages) for it in p
            if it.get("kind") == "opaque"],
        "focus_pages": [i + 1 for i in focus_pages],
        "focus_draft_pages": focus_draft_pages,
        "notes": [
            "套用後隱藏頁面可能被系統重新顯示、專注模式的頁面設定可能被重設；"
            "此草稿已把隱藏頁的 App 收進分類資料夾，全部頁面顯示時也維持 "
            f"{len(new_pages)} 頁。",
            "每一頁最多排 20 格（前 5 排），最下排留給桌布下方帶，"
            "套用後每一頁都會自動露出，不需要手動拖曳。",
            "重複圖示只保留一個（優先序：Dock → 看得到的頁 → 隱藏頁）；"
            "專注模式頁上的副本例外保留。",
            (f"第 {'、'.join(str(i + 1) for i in focus_pages)} 頁判斷為專注模式頁"
             "（隱藏頁且有兩個以上小工具），已原樣保留在原來的位置寫入"
             "（真機實測：專注頁移到別的位置會被 iOS 複製、省略會被刪除，"
             "原位置寫入則完整保留）。"
             if focus_pages else "沒有判斷為專注模式的頁面。"),
            "同名資料夾已合併成一個（分類的 App 併進你原有的同名資料夾）；"
            f"空資料夾移除了 {dropped_empty_folders} 個（裡面沒有 App）。",
            "這是草稿：按「預覽變更」看分組摘要，確認後才套用；套用前會自動備份。",
        ],
    }
    return new_model, report


def grouped_diff(before, after):
    """Diff lines plus (from -> to) counts, for large consolidations."""
    def first_map(m):
        out = {}
        for iid, name, where in placements(m):
            out.setdefault(iid, (name, where))
        return out

    b, a = first_map(before), first_map(after)
    groups = Counter()
    for iid, (name, where) in a.items():
        if iid in b and b[iid][1] != where:
            groups[(b[iid][1], where)] += 1
    group_rows = [{"from": f, "to": t, "count": c}
                  for (f, t), c in groups.most_common()]
    return {"changes": diff_models(before, after), "groups": group_rows}


if __name__ == "__main__":
    import sys
    raw = json.load(open(sys.argv[1]))
    model = parse_state(raw)
    print(json.dumps(summarize(model), ensure_ascii=False, indent=2))
    problems, warnings = validate(model)
    for p in problems:
        print("問題:", p)
    for w in warnings:
        print("提醒:", w)
