#!/usr/bin/env python3
"""本機主畫面編輯器 server（只在你的 Mac 上跑，綁 127.0.0.1）。

用法：
  python3 server.py                 # 連接 iPhone 讀取版面
  python3 server.py --fixture f.json  # 用檔案測試（不連手機，寫入只改記憶體）
然後用瀏覽器開 http://127.0.0.1:8765

讀寫都走 SpringBoard 的 icon state 通道（pymobiledevice3）：
讀取 getIconState、寫入 setIconState，寫入內容是手機自己格式的
round-trip（保留小工具條目與資料夾原始資料）。套用前自動備份，
寫入後重新讀取驗證；若有 App 遺失，自動把備份寫回去。
"""
import argparse
import asyncio
import copy
import json
import plistlib
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

sys.path.insert(0, str(Path(__file__).parent))
from layout_core import (build_raw_state, classify_problems,
                         diff_models,
                         enrich_names, focus_app_ids, focus_widget_ids,
                         grouped_diff, inventory, json_decode,
                         json_encode, gather_offscreen, mark_focus_pages,
                         membership_problems,
                         parse_state, placements, plan12, structure_summary,
                         summarize, validate, widget_guard_problems,
                         widget_locations)

BASE = Path(__file__).parent
BACKUP_DIR = BASE / "backups"
ICON_DIR = BASE / "icons"
PORT = 8765

FIXTURE = None
FIXTURE_STATE = None          # in-memory device state in fixture mode


CURRENT = {"model": None, "raw": None, "installed": {}}
ICON_PREFETCH = {"running": False}
ICON_LOCK = threading.Lock()


# ---------- device access ----------

def _friendly_error(e):
    msg = str(e)
    hints = []
    low = msg.lower()
    if "no device" in low or "not found" in low or "usbmux" in low:
        hints.append("找不到 iPhone：確認 USB 線是能傳資料的線、手機已解鎖，"
                     "並在手機上點了「信任這台電腦」")
    if "pair" in low or "trust" in low or "denied" in low:
        hints.append("配對未完成：解鎖 iPhone，點「信任這台電腦」後再試一次")
    if "lock" in low and "password" in low:
        hints.append("iPhone 目前鎖定中，請解鎖後再試")
    return ("；".join(hints) + ("（" + msg[-300:] + "）" if hints else msg[-500:]))


async def _with_springboard(fn):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.springboard import SpringBoardServicesService

    provider = await create_using_usbmux(connection_type="USB",
                                         pair_timeout=120)
    try:
        async with SpringBoardServicesService(lockdown=provider) as svc:
            return await fn(svc)
    finally:
        try:
            await provider.close()
        except Exception:
            pass


def _run_device(fn):
    try:
        return asyncio.run(_with_springboard(fn))
    except ImportError:
        raise RuntimeError(
            "找不到 pymobiledevice3。請用 run.command 啟動（它會自動安裝），"
            "或在終端機執行：python3 -m pip install pymobiledevice3")
    except Exception as e:
        raise RuntimeError(_friendly_error(e))


def read_device_state():
    if FIXTURE:
        return copy.deepcopy(FIXTURE_STATE)
    return _run_device(lambda svc: svc.get_icon_state())


async def _with_installation(fn):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.installation_proxy import (
        InstallationProxyService)

    provider = await create_using_usbmux(connection_type="USB",
                                         pair_timeout=120)
    try:
        async with InstallationProxyService(lockdown=provider) as svc:
            return await fn(svc)
    finally:
        try:
            await provider.close()
        except Exception:
            pass


def read_installed_user_apps():
    """Installed user apps as {bundle_id: display_name}; {} on failure."""
    if FIXTURE:
        return {}
    try:
        apps = asyncio.run(_with_installation(
            lambda svc: svc.get_apps(application_type="User")))
        out = {}
        for bid, meta in (apps or {}).items():
            name = (meta.get("CFBundleDisplayName")
                    or meta.get("CFBundleName") or bid)
            out[bid] = name
        return out
    except Exception as e:
        log_event("read_installed_user_apps 失敗: " + str(e))
        return {}


def offscreen_list(model, installed):
    placed = {iid for iid, _, _ in placements(model)}
    return [{"kind": "app", "id": iid, "name": name}
            for iid, name in installed.items() if iid not in placed]


def write_device_state(state):
    global FIXTURE_STATE
    if FIXTURE:
        FIXTURE_STATE = copy.deepcopy(state)
        return "（測試模式：只寫入記憶體，未碰手機）"
    _run_device(lambda svc: svc.set_icon_state(state))
    return "setIconState 已送出"


def fetch_icon(bundle_id):
    ICON_DIR.mkdir(exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in bundle_id)
    path = ICON_DIR / f"{safe}.png"
    if path.exists() and path.stat().st_size > 0:
        return path
    if FIXTURE:
        return None
    try:
        data = _run_device(lambda svc: svc.get_icon_pngdata(bundle_id))
        if data:
            path.write_bytes(data)
            return path
    except Exception:
        pass
    return None


def prefetch_icons(model):
    """Fetch every app icon over one connection, in the background."""
    if FIXTURE:
        return
    with ICON_LOCK:
        if ICON_PREFETCH["running"]:
            return
        ICON_PREFETCH["running"] = True

    def job():
        try:
            ids = [iid for iid, _, _ in placements(model)
                   if not iid.startswith("http")]
            ICON_DIR.mkdir(exist_ok=True)
            missing = []
            for iid in ids:
                safe = "".join(c if c.isalnum() or c in "._-" else "_"
                               for c in iid)
                p = ICON_DIR / f"{safe}.png"
                if not (p.exists() and p.stat().st_size > 0):
                    missing.append((iid, p))
            if not missing:
                return

            async def fetch_all(svc):
                for iid, p in missing:
                    try:
                        data = await svc.get_icon_pngdata(iid)
                        if data:
                            p.write_bytes(data)
                    except Exception:
                        pass

            _run_device(fetch_all)
        except Exception:
            pass
        finally:
            with ICON_LOCK:
                ICON_PREFETCH["running"] = False

    threading.Thread(target=job, daemon=True).start()


# ---------- backups ----------

BACKUP_NAME_MAX = 48


def sanitize_backup_name(name):
    """Clean a user-supplied backup name into a safe filename tag.

    Keeps letters/digits (including CJK), '.', '_' and '-'; spaces and
    everything else become '-'. Leading dots/dashes are stripped so the
    result can never traverse paths or hide files. Returns None when
    nothing usable remains (caller falls back to the default tag).
    """
    if not isinstance(name, str):
        return None
    out = []
    for ch in name.strip():
        if ch.isalnum() or ch in "._-":
            out.append(ch)
        elif ch.isspace():
            out.append("-")
        else:
            out.append("-")
    cleaned = "".join(out).strip(".-_")
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    cleaned = cleaned[:BACKUP_NAME_MAX].strip(".-_")
    return cleaned or None


def save_backup(raw, model, tag, custom_name=None):
    """Raw state as binary plist (preserves datetime/bytes exactly);
    model as tagged JSON. Falls back to tagged JSON for the raw state.

    The backup name keeps the historical `backup-<timestamp>-<tag>`
    shape so list_backups/load_backup_raw and old backups keep working.
    A sanitized custom name replaces the tag; collisions get a numeric
    suffix instead of overwriting an existing backup.
    """
    BACKUP_DIR.mkdir(exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    label = sanitize_backup_name(custom_name) or tag
    name = f"backup-{ts}-{label}"
    suffix = 2
    while ((BACKUP_DIR / f"{name}-raw.plist").exists()
           or (BACKUP_DIR / f"{name}-raw.json").exists()
           or (BACKUP_DIR / f"{name}-model.json").exists()):
        name = f"backup-{ts}-{label}-{suffix}"
        suffix += 1
    try:
        (BACKUP_DIR / f"{name}-raw.plist").write_bytes(
            plistlib.dumps(raw, fmt=plistlib.FMT_BINARY))
    except Exception:
        (BACKUP_DIR / f"{name}-raw.json").write_text(
            json.dumps(json_encode(raw), ensure_ascii=False, indent=2))
    (BACKUP_DIR / f"{name}-model.json").write_text(
        json.dumps(json_encode(model), ensure_ascii=False, indent=2))
    return name


def list_backups():
    BACKUP_DIR.mkdir(exist_ok=True)
    names = {f.name[:-10] for f in BACKUP_DIR.glob("*-raw.plist")}
    names |= {f.name[:-9] for f in BACKUP_DIR.glob("*-raw.json")}
    return sorted(names)


def load_backup_raw(name):
    plist_path = BACKUP_DIR / f"{name}-raw.plist"
    if plist_path.exists():
        return plistlib.loads(plist_path.read_bytes())
    json_path = BACKUP_DIR / f"{name}-raw.json"
    if json_path.exists():
        return json_decode(json.loads(json_path.read_text()))
    return None


# ---------- HTTP ----------

def log_event(text):
    """Append a diagnostic line to server.log (local only, on the Mac)."""
    try:
        with open(BASE / "server.log", "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        try:
            with open(BASE / "server.log", "a", encoding="utf-8") as f:
                f.write("[%s] %s %s\n" % (self.log_date_time_string(), self.command, self.path))
        except Exception:
            pass

    def send_json(self, obj, code=200):
        body = json.dumps(json_encode(obj), ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                body = (BASE / "editor.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/health":
                self.send_json({"ok": True, "fixture": bool(FIXTURE)})
            elif path == "/api/state":
                raw = read_device_state()
                model = parse_state(raw)
                CURRENT["installed"] = read_installed_user_apps()
                enrich_names(model, CURRENT["installed"])
                CURRENT["raw"], CURRENT["model"] = raw, model
                problems, warnings = validate(model)
                log_event("state 讀取完成: " + json.dumps(
                    summarize(model), ensure_ascii=False))
                for line in structure_summary(model):
                    log_event("  " + line)
                log_event(f"  validate: problems={problems} "
                          f"warnings={len(warnings)}項")
                prefetch_icons(model)
                self.send_json({"model": model, "summary": summarize(model),
                                "problems": problems, "warnings": warnings,
                                "offscreen": offscreen_list(
                                    model, CURRENT["installed"])})
            elif path.startswith("/api/icon/"):
                bundle_id = unquote(path[len("/api/icon/"):])
                p = fetch_icon(bundle_id)
                if p is None:
                    self.send_json({"error": "no icon"}, 404)
                else:
                    body = p.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            elif path == "/api/backups":
                self.send_json({"backups": list_backups()})
            elif path == "/api/inventory":
                raw = read_device_state()
                model = parse_state(raw)
                CURRENT["raw"], CURRENT["model"] = raw, model
                self.send_json(inventory(model))
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            log_event("GET 錯誤: " + traceback.format_exc())
            self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json_decode(json.loads(self.rfile.read(length) or b"{}"))
            if path == "/api/preview":
                self.send_json(self._preview(payload["model"]))
            elif path == "/api/apply":
                self._apply(payload["model"])
            elif path == "/api/backup":
                self._backup(payload.get("name"))
            elif path == "/api/restore":
                self._restore(payload["backup"])
            elif path == "/api/plan12":
                self._plan12(payload.get("visible_pages"))
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            log_event("POST 錯誤: " + traceback.format_exc())
            self.send_json({"error": str(e)}, 500)

    def _preview(self, model):
        problems, warnings = validate(model)
        notes, changes, groups = [], [], []
        blocking, preexisting = problems, []
        error = None
        if CURRENT["model"] is not None:
            blocking, preexisting = classify_problems(CURRENT["model"], model)
            member = membership_problems(CURRENT["model"], model)
            blocking = blocking + member + widget_guard_problems(
                CURRENT["model"], model)
            try:
                gmodel, gathered = gather_offscreen(
                    model, CURRENT.get("installed") or {})
                new_raw, notes = build_raw_state(gmodel, CURRENT["raw"])
                effective = parse_state(new_raw)
                grouped = grouped_diff(CURRENT["model"], effective)
                changes, groups = grouped["changes"], grouped["groups"]
                if gathered:
                    changes = changes + [
                        "收進「少少用」（不在主畫面上的 App）："
                        + "、".join(gathered)]
            except Exception as e:
                error = f"預覽計算失敗：{e}"
                log_event("preview build 錯誤: " + traceback.format_exc())
        log_event(f"preview: blocking={blocking} preexisting={preexisting} "
                  f"warnings={len(warnings)}項 changes={len(changes)}項 "
                  f"error={error}")
        return {"problems": blocking, "preexisting": preexisting,
                "warnings": warnings, "notes": notes,
                "changes": changes, "groups": groups,
                "error": error, "summary": summarize(model)}

    def _plan12(self, visible_pages):
        raw = read_device_state()
        model = parse_state(raw)
        CURRENT["raw"], CURRENT["model"] = raw, model
        draft, report = plan12(model, visible_pages)
        # Draft items built from raw dicts may lack display names
        # (iconType=app apps show bundle ids); fill them like _state.
        try:
            installed = read_installed_user_apps()
            CURRENT["installed"] = installed
            enrich_names(draft, installed)
        except Exception as exc:  # names are cosmetic; never block draft
            log_event(f"plan12 補 App 名稱失敗（不影響草稿）: {exc}")
        problems, warnings = validate(draft)
        problems = problems + membership_problems(model, draft)
        self.send_json({"model": draft, "report": report,
                        "problems": problems, "warnings": warnings,
                        "summary": summarize(draft)})

    def _apply(self, model):
        # Sequential list write (formatVersion 2). Pages are capped
        # at 20 cells by the editor, so row 6 stays empty and the
        # wallpaper bottom strip shows on every page. Safety net:
        # backup first, read back and verify, auto-restore on loss.
        before_raw = read_device_state()
        before_model = parse_state(before_raw)
        # Only problems this edit introduces (or worsens) block apply;
        # quirks already present in the phone's own layout are reported
        # but do not stop an unrelated move.
        blocking, preexisting = classify_problems(before_model, model)
        member = membership_problems(before_model, model)
        blocking = blocking + member + widget_guard_problems(
            before_model, model)
        _, warnings = validate(model)
        log_event(f"apply 請求: blocking={blocking} "
                  f"preexisting={preexisting}")
        if blocking:
            self.send_json({"error": "版面有問題，無法套用",
                            "problems": blocking,
                            "preexisting": preexisting}, 400)
            return
        backup = save_backup(before_raw, before_model, "before-apply")
        fwids = focus_widget_ids(before_model)
        mark_focus_pages(before_model, fwids)
        fapp_ids = focus_app_ids(before_model)
        installed = read_installed_user_apps()
        CURRENT["installed"] = installed
        gmodel, gathered = gather_offscreen(model, installed)
        if gathered:
            log_event("apply 前收進少少用: " + "、".join(gathered))
        new_raw, notes = build_raw_state(gmodel, before_raw)
        out = write_device_state(new_raw)
        time.sleep(1)
        after_raw = read_device_state()
        after_model = parse_state(after_raw)
        # iOS adds installed apps missing from the written state onto
        # pages; gather any such additions into the trash folder and
        # write once more (max 2 rounds) so pages stay clean.
        for _round in range(2):
            intended_ids = {iid for iid, _, _ in placements(
                parse_state(new_raw))} | fapp_ids
            after_names = {iid: n for iid, n, _ in placements(after_model)}
            added = {iid: after_names[iid] for iid in after_names
                     if iid not in intended_ids}
            if not added:
                break
            log_event("iOS 補上的 App，收進少少用: "
                      + "、".join(added.values()))
            mark_focus_pages(after_model, fwids)
            gmodel, _g = gather_offscreen(after_model, added)
            new_raw, _n = build_raw_state(gmodel, after_raw)
            write_device_state(new_raw)
            time.sleep(1)
            after_raw = read_device_state()
            after_model = parse_state(after_raw)

        before_ids = {iid for iid, _, _ in placements(before_model)}
        after_ids = {iid for iid, _, _ in placements(after_model)}
        missing = sorted(before_ids - after_ids)
        # Widgets are not app placements, so check them separately: a
        # widget iOS dropped on write must trigger the same restore.
        before_widgets = widget_locations(before_model)
        after_widgets = widget_locations(after_model)
        missing_widgets = sorted(
            name for sig, (name, _i) in before_widgets.items()
            if sig not in after_widgets)
        if missing_widgets:
            missing = missing + [f"小工具「{n}」" for n in missing_widgets]
        if missing:
            log_event(f"apply 寫入後遺失 {missing}，自動還原備份 {backup}")
            # Something was lost on the way: put the backup straight
            # back (list form, faithful duplicates).
            restore_raw, _n = build_raw_state(before_model, before_raw,
                                              merge_duplicates=False)
            write_device_state(restore_raw)
            time.sleep(1)
            restored = parse_state(read_device_state())
            CURRENT["raw"], CURRENT["model"] = before_raw, restored
            names = {iid: n for iid, n, _ in placements(before_model)}
            self.send_json({
                "error": "寫入後有 App 或小工具不見了，已自動還原套用前的版面："
                         + "、".join(names.get(i, i) for i in missing),
                "backup": backup, "restored": True}, 500)
            return

        effective = parse_state(new_raw)
        CURRENT["raw"], CURRENT["model"] = after_raw, after_model
        log_event(f"apply 成功: backup={backup} "
                  f"verify_diff={diff_models(effective, after_model)}")
        self.send_json({"ok": True, "backup": backup, "write": out,
                        "notes": notes, "preexisting": preexisting,
                        "verify_diff": diff_models(effective, after_model),
                        "changes": diff_models(before_model, after_model),
                        "warnings": warnings})

    def _backup(self, custom_name=None):
        """Manual snapshot of the phone's current layout, no write."""
        raw = read_device_state()
        model = parse_state(raw)
        CURRENT["raw"], CURRENT["model"] = raw, model
        name = save_backup(raw, model, "manual", custom_name=custom_name)
        summary = summarize(model)
        log_event(f"手動備份完成: {name} {summary}")
        cleaned = sanitize_backup_name(custom_name)
        note = None
        if custom_name and cleaned and cleaned not in name:
            note = f"名稱已調整為「{cleaned}」"
        elif custom_name and not cleaned:
            note = "名稱無法使用，已改用預設名稱"
        self.send_json({"ok": True, "backup": name, "summary": summary,
                        "name_note": note})

    def _restore(self, name):
        if "/" in name or "\\" in name or ".." in name:
            self.send_json({"error": "備份名稱不正確"}, 400)
            return
        layout = load_backup_raw(name)
        if layout is None:
            self.send_json({"error": "找不到這份備份"}, 404)
            return
        current_raw = read_device_state()
        save_backup(current_raw, parse_state(current_raw), "before-restore")
        backup_model = parse_state(layout)
        # Exclude the Focus page from the restore write too: iOS
        # preserves it and would duplicate it (device-verified).
        fwids = focus_widget_ids(parse_state(current_raw))
        mark_focus_pages(backup_model, fwids)
        # Restore stays allowed (it is the recovery path), but a widget
        # page mismatch vs the phone can duplicate/drop a Focus page;
        # log it so the result can be checked on the phone.
        widget_warnings = widget_guard_problems(
            parse_state(current_raw), backup_model)
        if widget_warnings:
            log_event("還原小工具頁位警告: " + "；".join(widget_warnings))
        fapp_ids = focus_app_ids(backup_model)
        installed = read_installed_user_apps()
        CURRENT["installed"] = installed
        gmodel, gathered = gather_offscreen(backup_model, installed)
        if gathered:
            log_event("還原時收進少少用: " + "、".join(gathered))
        layout, _n = build_raw_state(gmodel, layout,
                                     merge_duplicates=False)
        out = write_device_state(layout)
        time.sleep(1)
        after_raw = read_device_state()
        after_model = parse_state(after_raw)
        for _round in range(2):
            intended_ids = {iid for iid, _, _ in placements(
                parse_state(layout))} | fapp_ids
            after_names = {iid: n for iid, n, _ in placements(after_model)}
            added = {iid: after_names[iid] for iid in after_names
                     if iid not in intended_ids}
            if not added:
                break
            log_event("還原後 iOS 補上的 App，收進少少用: "
                      + "、".join(added.values()))
            mark_focus_pages(after_model, fwids)
            gmodel, _g = gather_offscreen(after_model, added)
            layout, _n = build_raw_state(gmodel, after_raw,
                                         merge_duplicates=False)
            write_device_state(layout)
            time.sleep(1)
            after_raw = read_device_state()
            after_model = parse_state(after_raw)
        CURRENT["raw"], CURRENT["model"] = after_raw, after_model
        self.send_json({"ok": True, "write": out, "model": after_model,
                        "widget_warnings": widget_warnings,
                        "summary": summarize(after_model)})


def main():
    global FIXTURE, FIXTURE_STATE
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", help="用 JSON 檔測試，不連手機")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    FIXTURE = args.fixture
    if FIXTURE:
        FIXTURE_STATE = json_decode(json.loads(Path(FIXTURE).read_text()))
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as e:
        print(f"無法啟動：連接埠 {args.port} 可能已被占用（{e}）。")
        print("先關閉先前開啟的編輯器終端機視窗，再重新執行。")
        sys.exit(1)
    print(f"編輯器已啟動：http://127.0.0.1:{args.port}")
    print("按 Ctrl+C 結束。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("已結束。")


if __name__ == "__main__":
    main()
