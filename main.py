"""Fenn plugin: browse installed Windows apps and launch their uninstallers."""
import ctypes
import base64
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import winreg
from ctypes import wintypes

UNINSTALL_ROOT = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
HIVES = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
VIEWS = (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY)
REFRESH_SECONDS = 2
ICON_DIR = os.path.join(os.environ.get(
    "FENN_DATA_DIR",
    os.path.join(os.environ.get("APPDATA", ""), "Fenn", "plugin-data", "app-manager")
), "icons")

apps = []
query = ""
selected = None
confirming = False
status = ""
loading = True
incoming = queue.Queue()
scan_updates = queue.Queue()
scan_running = False
icon_running = False
next_refresh = 0


def send(message):
    print(json.dumps(message, ensure_ascii=False), flush=True)


def read_value(key, name, default=""):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return default


def app_key(app):
    return (app["name"].casefold(), app["uninstall"].casefold())


def scan_apps(publish=None):
    """Read uninstall entries, publishing partial lists as they are discovered."""
    found = {}
    for hive in HIVES:
        for view in VIEWS:
            try:
                root = winreg.OpenKey(hive, UNINSTALL_ROOT, 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with root:
                count = winreg.QueryInfoKey(root)[0]
                for i in range(count):
                    try:
                        subkey_name = winreg.EnumKey(root, i)
                        with winreg.OpenKey(root, subkey_name) as key:
                            name = str(read_value(key, "DisplayName")).strip()
                            uninstall = str(read_value(key, "UninstallString")).strip()
                            if (not name or not uninstall or
                                    read_value(key, "SystemComponent", 0) == 1 or
                                    read_value(key, "NoRemove", 0) == 1):
                                continue
                            version = str(read_value(key, "DisplayVersion")).strip()
                            publisher = str(read_value(key, "Publisher")).strip()
                            display_icon = str(read_value(key, "DisplayIcon")).strip()
                            identity = (name.casefold(), uninstall.casefold())
                            found.setdefault(identity, {
                                "name": name, "version": version,
                                "publisher": publisher, "uninstall": uninstall,
                                "display_icon": display_icon,
                                "icon_path": cached_icon_path(display_icon),
                            })
                            if publish and len(found) % 2 == 0:
                                publish(sorted(found.values(), key=lambda app: app["name"].casefold()))
                    except OSError:
                        continue
    return sorted(found.values(), key=lambda app: app["name"].casefold())


def icon_source(value):
    value = os.path.expandvars(str(value or "").strip())
    if value.startswith('"'):
        end = value.find('"', 1)
        value = value[1:end] if end > 0 else value.strip('"')
    else:
        value = re.sub(r",\s*-?\d+\s*$", "", value)
        if not os.path.isfile(value):
            value = value.split(",", 1)[0].strip()
    return value if os.path.isfile(value) else None


def icon_target(source):
    name = hashlib.sha1(source.casefold().encode("utf-8")).hexdigest() + ".png"
    return os.path.join(ICON_DIR, name)


def cached_icon_path(display_icon):
    source = icon_source(display_icon)
    if not source:
        return None
    target = icon_target(source)
    return target if os.path.isfile(target) else None


def app_image(app, size=28):
    path = app.get("icon_path")
    if path and os.path.isfile(path):
        try:
            encoded = app.get("icon_base64")
            if encoded is None:
                with open(path, "rb") as icon_file:
                    encoded = base64.b64encode(icon_file.read()).decode("ascii")
                app["icon_base64"] = encoded
            return {"type": "image", "base64": encoded,
                    "width": size, "height": size, "rounding": 5}
        except OSError:
            pass
    return {"type": "icon", "icon": "app-window", "size": size, "color": "accent"}


def extract_icons(new_apps):
    """Extract missing icons in a worker so app scanning and the UI stay responsive."""
    jobs = []
    for app in new_apps:
        source = icon_source(app.get("display_icon"))
        if not source:
            continue
        target = icon_target(source)
        app["icon_path"] = target
        if not os.path.isfile(target):
            jobs.append({"source": source, "target": target})
    if not jobs:
        publish_scan("icons", new_apps)
        return

    script = r'''$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Drawing
$jobs = [Console]::In.ReadToEnd() | ConvertFrom-Json
foreach ($job in $jobs) {
  try {
    if ([IO.Path]::GetExtension($job.source) -ieq '.ico') { $icon = [Drawing.Icon]::new($job.source) }
    else { $icon = [Drawing.Icon]::ExtractAssociatedIcon($job.source) }
    if ($icon) {
      $bitmap = $icon.ToBitmap()
      $tmp = $job.target + '.tmp.png'
      $bitmap.Save($tmp, [Drawing.Imaging.ImageFormat]::Png)
      $bitmap.Dispose(); $icon.Dispose()
      Move-Item -LiteralPath $tmp -Destination $job.target -Force
    }
  } catch {}
}'''
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell:
        try:
            os.makedirs(ICON_DIR, exist_ok=True)
            subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                input=json.dumps(jobs), text=True, encoding="utf-8",
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=45, check=False, shell=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    publish_scan("icons", new_apps)


def matches(app):
    haystack = " ".join((app["name"], app["publisher"], app["version"])).casefold()
    return query.casefold() in haystack


def text(value, size="body", color="text", wrap=False):
    return {"type": "text", "text": str(value), "size": size, "color": color, "wrap": wrap}


def button(identifier, label, icon=None, primary=False, width=None):
    out = {"type": "button", "id": identifier, "label": label, "primary": primary}
    if icon:
        out["icon"] = icon
    if width is not None:
        out["width"] = width
    return out


def draw():
    filtered = [app for app in apps if matches(app)]
    send({"type": "tile", "view": {"type": "row", "align": "center", "children": [
        {"type": "icon", "icon": "app-window", "size": 20, "color": "accent"},
        text("Apps · {}".format(len(apps)), "small")
    ]}})

    children = [
        {"type": "row", "align": "center", "children": [
            text("Installed apps", "title"),
            {"type": "spacer"},
            button("refresh", "Refresh", "arrow-clockwise"),
        ]},
        # width=0 lets Fenn stretch the search input to the available edge.
        {"type": "input", "id": "search", "value": query,
         "hint": "Search name or publisher", "width": 528, "live": True},
        text(("Loading installed apps…" if loading else
              "{} apps found · Select one to review its uninstaller.".format(len(filtered))),
             "small", "dim", True),
    ]

    if selected is not None and 0 <= selected < len(apps):
        app = apps[selected]
        children.extend([
            {"type": "divider"},
            app_image(app, 44),
            text(app["name"], "title", wrap=True),
            text(" · ".join(value for value in (app["publisher"], app["version"]) if value)
                 or "No publisher/version listed", "small", "dim", True),
        ])
        if confirming:
            children.extend([
                text("Uninstall this app?", "title", "red"),
                text("This opens the app's registered Windows uninstaller. Windows may ask for administrator approval.",
                     "small", "dim", True),
                {"type": "row", "children": [
                    button("cancel", "Cancel"),
                    button("confirm", "Uninstall", "trash", True),
                ]},
            ])
        else:
            children.append({"type": "row", "children": [
                button("uninstall", "Uninstall…", "trash", True),
                button("back", "Back"),
            ]})
    else:
        items = []
        for i, app in enumerate(filtered[:100]):
            item = {
                "id": "app:{}".format(apps.index(app)),
                "title": app["name"],
                "subtitle": app["publisher"] or "Installed app",
                "icon": "app-window",
                "selected": False,
            }
            if app["version"]:
                item["trailing"] = app["version"]
            items.append(item)
        # Keep all apps inside Fenn's native compact list control. Adding each
        # custom row directly to the page made Fenn stretch them across the
        # full page height, leaving AIMP at the top and the rest at the bottom.
        children.append({"type": "list", "items": items})
        if len(filtered) > 100:
            children.append(text("Showing the first 100 matches. Search to narrow the list.", "small", "dim", True))
    if loading and not apps:
        children.append(text("The app list will fill as entries are found.", "small", "dim", True))
    if status:
        children.append(text(status, "small", "dim", True))
    send({"type": "page", "view": {
        "type": "column", "gap": 8, "align": "start", "justify": "start",
        # Only the long app list scrolls. Detail/confirmation controls stay
        # immediately after their text instead of being pushed to the bottom.
        "scroll": selected is None, "id": "app-manager-page", "children": children,
    }})


def launch_uninstaller(app):
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    def parse(command):
        argc = ctypes.c_int()
        argv = shell32.CommandLineToArgvW(command, ctypes.byref(argc))
        if not argv:
            raise ValueError("Could not parse the registered uninstall command.")
        try:
            return [argv[i] for i in range(argc.value)]
        finally:
            kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))

    command = os.path.expandvars(str(app["uninstall"])).strip()
    args = parse(command)
    if not args:
        raise ValueError("The registered uninstall command is empty.")
    # Some uninstallers register an unquoted executable path containing spaces.
    if not os.path.isfile(args[0]) and not command.startswith('"'):
        for match in re.finditer(r"\s+", command):
            executable = command[:match.start()].strip().strip('"')
            if os.path.isfile(executable):
                tail = command[match.end():].strip()
                args = [executable] + (parse(tail) if tail else [])
                break
    if os.path.basename(args[0]).casefold() in ("msiexec", "msiexec.exe"):
        for i, arg in enumerate(args[1:], 1):
            if arg[:2].casefold() == "/i":
                args[i] = "/X" + arg[2:]
                break
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p
    executable = args[0]
    parameters = subprocess.list2cmdline(args[1:]) if len(args) > 1 else None
    result = shell32.ShellExecuteW(
        None, "open", executable, parameters,
        os.path.dirname(executable) or None, 1,
    )
    result_value = result or 0
    if result_value <= 32:
        raise OSError("Windows could not open the registered uninstaller (ShellExecute error {}).".format(
            result_value))


def publish_scan(kind, result):
    scan_updates.put((kind, result))


def start_scan():
    global scan_running, next_refresh
    if scan_running:
        return
    scan_running = True
    next_refresh = time.monotonic() + REFRESH_SECONDS

    def worker():
        try:
            result = scan_apps(lambda partial: publish_scan("partial", partial))
            publish_scan("complete", result)
        except Exception as exc:
            publish_scan("error", str(exc))

    threading.Thread(target=worker, name="app-registry-scan", daemon=True).start()


def start_icon_extraction(icon_apps):
    global icon_running
    if icon_running:
        return
    icon_running = True

    def worker():
        try:
            extract_icons(icon_apps)
        except Exception:
            publish_scan("icons", icon_apps)

    threading.Thread(target=worker, name="app-icon-extraction", daemon=True).start()


def set_apps(new_apps):
    global apps, selected
    selected_identity = apps[selected] if selected is not None and 0 <= selected < len(apps) else None
    apps = new_apps
    if selected_identity is not None:
        key = app_key(selected_identity)
        selected = next((i for i, app in enumerate(apps) if app_key(app) == key), None)


def read_messages():
    try:
        for raw_line in sys.stdin:
            incoming.put(raw_line)
    finally:
        incoming.put(None)


def main():
    global query, selected, confirming, status, loading, scan_running, icon_running, next_refresh
    draw()
    start_scan()
    threading.Thread(target=read_messages, daemon=True).start()
    while True:
        # Drain background registry results before waiting for a user action.
        changed = False
        while True:
            try:
                kind, result = scan_updates.get_nowait()
            except queue.Empty:
                break
            if kind in ("partial", "complete"):
                # Keep the selected app stable while a scan already in flight
                # finishes. Partial snapshots can omit it and collapse the view.
                if kind == "complete" or selected is None:
                    set_apps(result)
                    changed = True
                if kind == "complete":
                    scan_running = False
                    next_refresh = time.monotonic() + REFRESH_SECONDS
                    loading = False
                    if selected is None:
                        status = ""
                    start_icon_extraction(result)
                elif selected is None:
                    loading = True
            elif kind == "icons":
                icon_running = False
                paths = {app_key(app): app.get("icon_path") for app in result}
                for app in apps:
                    path = paths.get(app_key(app))
                    if path and os.path.isfile(path):
                        app["icon_path"] = path
                        app.pop("icon_base64", None)
                changed = True
            elif kind == "error":
                scan_running = False
                loading = False
                status = "Could not refresh installed apps: {}".format(result)
                next_refresh = time.monotonic() + REFRESH_SECONDS
                changed = True
        if changed:
            draw()

        if time.monotonic() >= next_refresh and not scan_running and selected is None and not confirming:
            loading = True
            start_scan()
            draw()
        if scan_running or selected is not None or confirming:
            timeout = 0.25
        else:
            timeout = max(0, min(0.25, next_refresh - time.monotonic()))
        try:
            line = incoming.get(timeout=timeout)
        except queue.Empty:
            continue
        if line is None:
            break
        try:
            message = json.loads(line)
        except (ValueError, TypeError):
            continue
        if message.get("type") == "shutdown":
            break
        if message.get("type") == "tile_click":
            send({"type": "open_page"})
            continue
        if message.get("type") == "page_close" and selected is not None:
            # Treat Fenn's header back arrow as Back from details/confirmation.
            selected = None
            confirming = False
            status = ""
            next_refresh = time.monotonic() + REFRESH_SECONDS
            draw()
            send({"type": "open_page"})
            continue
        if message.get("type") != "event":
            continue
        event_id = str(message.get("id", ""))
        value = message.get("value", message.get("text", ""))
        status = ""
        if event_id == "search":
            query = str(value or "")
            selected = None
            confirming = False
            next_refresh = time.monotonic() + REFRESH_SECONDS
        elif event_id == "refresh":
            if selected is None and not confirming and not scan_running:
                loading = True
                start_scan()
        elif event_id.startswith("app:"):
            try:
                selected = int(event_id.split(":", 1)[1])
                confirming = False
                next_refresh = time.monotonic() + REFRESH_SECONDS
            except ValueError:
                pass
        elif event_id == "uninstall" and selected is not None:
            confirming = True
        elif event_id == "cancel":
            confirming = False
        elif event_id in ("back", "clear"):
            selected = None
            confirming = False
            next_refresh = time.monotonic() + REFRESH_SECONDS
        elif event_id == "confirm" and confirming and selected is not None:
            try:
                app = apps[selected]
                launch_uninstaller(app)
                status = "Opened the uninstaller for {}.".format(app["name"])
            except Exception as exc:
                status = "Could not start the uninstaller: {}".format(exc)
            confirming = False
        draw()


if __name__ == "__main__":
    main()
