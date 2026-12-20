"""
ACEForge — Entry Point
Launches the full app as a pywebview desktop window.
"""

import sys
import os
from pathlib import Path


def get_icon() -> str:
    """Find AF_Icon.ico in all the places PyInstaller might put it."""
    candidates = []
    if hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)
        candidates += [
            base / "AF_Icon.ico",
            base / "aceforge" / "AF_Icon.ico",
        ]
    here = Path(__file__).parent
    candidates += [
        here.parent / "AF_Icon.ico",
        here / "AF_Icon.ico",
        Path.cwd() / "AF_Icon.ico",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return ""


def get_index_html() -> Path:
    """
    Find index.html in all the places PyInstaller might put it.
    PyInstaller one-file mode extracts to a temp folder at sys._MEIPASS.
    We search exhaustively and print every candidate so errors are debuggable.
    """
    candidates = []

    if hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)
        candidates += [
            base / "aceforge" / "web" / "index.html",
            base / "web" / "index.html",
            base / "index.html",
        ]

    # Dev mode — relative to this file
    here = Path(__file__).parent
    candidates += [
        here / "web" / "index.html",
        here.parent / "aceforge" / "web" / "index.html",
        Path.cwd() / "aceforge" / "web" / "index.html",
        Path.cwd() / "web" / "index.html",
    ]

    for path in candidates:
        if path.exists():
            return path

    # None found — write a debug report beside the exe so the user can send it
    debug_lines = ["ACEForge could not find index.html\n", f"sys._MEIPASS: {getattr(sys,'_MEIPASS','not set')}\n", f"__file__: {__file__}\n", f"cwd: {os.getcwd()}\n", "\nSearched:\n"]
    debug_lines += [f"  {'EXISTS' if p.exists() else 'missing'}: {p}\n" for p in candidates]

    # Also list what IS in _MEIPASS so we can see where files landed
    if hasattr(sys, "_MEIPASS"):
        debug_lines.append("\nContents of _MEIPASS:\n")
        for root, dirs, files in os.walk(sys._MEIPASS):
            for f in files:
                debug_lines.append(f"  {os.path.join(root, f)}\n")

    debug_path = Path(sys.executable).parent / "aceforge_debug.txt" if not hasattr(sys, "_MEIPASS") else Path(sys._MEIPASS).parent / "aceforge_debug.txt"
    try:
        with open(debug_path, "w") as fh:
            fh.writelines(debug_lines)
    except Exception:
        pass

    raise FileNotFoundError(
        f"index.html not found. A debug report was written to: {debug_path}\n"
        f"Searched {len(candidates)} locations."
    )


def _app_version() -> str:
    """Best-effort running version (mirrors AppAPI.get_version), used only to
    decide when the WebView2 cache must be invalidated. '' if unknown."""
    try:
        if hasattr(sys, "_MEIPASS"):
            ver_file = Path(sys.executable).parent / "VERSION.txt"
        else:
            ver_file = Path(__file__).parent.parent / "VERSION.txt"
        if ver_file.exists():
            first = ver_file.read_text(encoding="utf-8").splitlines()[0]
            token = first.strip().split()[-1].lstrip("vV")
            if token and all(c.isdigit() or c == "." for c in token):
                return token
    except Exception:
        pass
    return ""


def _is_dev_mode() -> bool:
    """Dev mode = running from source (not a PyInstaller bundle), or forced with
    ACEFORGE_DEV=1. In dev the UI files change between launches, so the cache is
    always cleared to avoid serving stale markup."""
    return (not hasattr(sys, "_MEIPASS")) or os.environ.get("ACEFORGE_DEV") == "1"


def _clear_webview_http_cache():
    """Delete WebView2's HTTP/code/GPU caches (never 'Local Storage', which holds
    user prefs). Safe no-op if the folders are absent or held open."""
    import shutil
    profile = Path(os.environ.get("APPDATA", "")) / "pywebview" / "EBWebView" / "Default"
    for sub in ("Cache", "Code Cache", "GPUCache"):
        try:
            shutil.rmtree(profile / sub, ignore_errors=True)
        except Exception:
            pass


def _cache_bust_needed() -> bool:
    """Decide whether to invalidate the WebView2 cache this launch.

    The previous code cleared the cache AND disabled HTTP caching on *every*
    launch, forcing the Edge engine to re-fetch and re-compile the ~2 MB inlined
    UI from scratch every run — a cold start every time. That was a dev-time
    guard against stale UI, but it shipped into releases and made the installed
    app feel slow.

    Now we only invalidate when it matters:
      - dev mode: always (source files change between launches);
      - installed: only when the app version changed since the last launch
        (i.e. right after an update), so a new release's UI is never served
        stale. Same-version relaunches keep the cache for a fast warm start.
    """
    if _is_dev_mode():
        return True
    try:
        from aceforge.config import get_config_path
        marker = get_config_path().parent / "ui_cache_version.txt"
        current = _app_version()
        previous = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
        if (not marker.exists()) or (current and current != previous):
            marker.write_text(current, encoding="utf-8")
            return True
        return False
    except Exception:
        # If we can't decide, fall back to the safe (slower) behaviour of
        # clearing, so the user is never stuck on stale UI.
        return True


def main():
    # Only invalidate the WebView2 cache when it actually matters (dev, or a
    # version change). On ordinary warm launches we leave caching on so the big
    # inlined UI loads from cache instead of being rebuilt — the key startup win.
    if _cache_bust_needed():
        _clear_webview_http_cache()
        _prev_args = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
        if "--disable-http-cache" not in _prev_args:
            os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
                (_prev_args + " ").lstrip() + "--disable-http-cache --disk-cache-size=1"
            ).strip()
    try:
        import webview
    except ImportError:
        # Fallback: open in browser
        try:
            html = get_index_html()
            import webbrowser
            webbrowser.open(html.as_uri())
        except Exception as e:
            _show_error_window(str(e))
        return

    try:
        html_path = get_index_html()
    except FileNotFoundError as e:
        _show_error_window(str(e))
        return

    from aceforge.app_api import AppAPI
    from aceforge.config import Config

    config = Config()
    api = AppAPI(config)

    icon_path = get_icon()

    window = webview.create_window(
        title="ACEForge — Weenie Workbench",
        url=str(html_path),
        js_api=api,
        width=1340,
        height=880,
        min_size=(1024, 700),
        background_color="#ede4ce",
        text_select=False,
    )

    api.set_window(window)
    # http_server=True serves local files over http://127.0.0.1 instead of file://.
    # WebView2 (the Edge engine pywebview uses on Windows) has a known bug where native
    # <select> dropdown popups silently fail to render when the page origin is file://.
    # Pass the warm function so pywebview runs it on a worker thread once the GUI
    # loop is up — this is what keeps the index build off the startup path.
    webview.start(_warm_dat_index, (api,),
                  debug=False, private_mode=False, http_server=True,
                  icon=icon_path if icon_path else None)


def _warm_dat_index(api):
    """Pre-build the DAT index in the background so the first 3D model preview is
    fast. Runs on a pywebview worker thread AFTER the window is up, so it never
    delays startup. Best-effort: if the user opens the model picker before this
    finishes, get_shared_db's lock just makes that call wait for this one build
    rather than starting a second — worst case is identical to lazy loading."""
    import time
    try:
        time.sleep(2)  # let the window render and settle first
        path = api._resolve_portal_dat()
        if not path or not os.path.exists(path):
            return
        from aceforge.dat_loader import get_shared_db
        get_shared_db(path)  # one-time index walk, off the GUI thread
    except Exception:
        pass


def _show_error_window(message: str):
    """Last-resort: show the error in a basic tkinter window if pywebview fails."""
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("ACEForge — Startup Error", message)
        root.destroy()
    except Exception:
        print("ACEForge ERROR:", message)


if __name__ == "__main__":
    main()
