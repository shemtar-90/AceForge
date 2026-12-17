"""ACEForge ConfigMixin
Extracted verbatim from app_api.py (Phase 3 refactor)."""

import re
import threading
import json
import os
from pathlib import Path
from datetime import datetime
from .config import Config
from .skill_loader import SkillLoader
from .sql_parser import parse_and_save_files
from .json_to_sql import extract_and_convert as _json_to_sql
from .quest_templates import get_all_templates, get_template_fields, run_template
from .emote_parser import parse_emote_text


class ConfigMixin:
    def get_config(self) -> dict:
        return {
            "server_name":  self.config.server_name,
            "author":       self.config.get("author", ""),
            "output_dir":   self.config.output_dir,
            "weenie_output_dir": self.config.get("weenie_output_dir", ""),
            "recipe_output_dir": self.config.get("recipe_output_dir", ""),
            "quest_output_dir":  self.config.get("quest_output_dir", ""),
            "event_output_dir":  self.config.get("event_output_dir", ""),
            "clothingbase_output_dir": self.config.get("clothingbase_output_dir", ""),
            "wcid_ranges":  self.config.get_wcid_ranges(),
            "base_wcid_ranges": self.config.get_base_wcid_ranges(),
            "auto_open_folder": self.config.get("auto_open_folder", True),
        }

    def save_config(self, data: dict) -> dict:
        try:
            if "server_name" in data: self.config.server_name = data["server_name"]
            if "author"      in data: self.config.set("author", data["author"])
            if "output_dir"  in data: self.config.output_dir  = data["output_dir"]
            for _k in ("weenie_output_dir", "recipe_output_dir",
                       "quest_output_dir", "event_output_dir",
                       "clothingbase_output_dir"):
                if _k in data:
                    self.config.set(_k, str(data[_k] or "").strip())
            if "wcid_ranges" in data:
                self.config.set("wcid_ranges", data["wcid_ranges"])
            if "base_wcid_ranges" in data and isinstance(data["base_wcid_ranges"], list):
                cleaned = []
                for r in data["base_wcid_ranges"]:
                    try:
                        cleaned.append({
                            "key":     str(r.get("key") or "").strip(),
                            "name":    str(r.get("name") or "").strip(),
                            "min":     int(r["min"]),
                            "max":     int(r["max"]),
                            "folder":  str(r.get("folder") or "").strip(),
                            "builtin": bool(r.get("builtin", False)),
                        })
                    except (KeyError, TypeError, ValueError, AttributeError):
                        continue
                if cleaned:
                    self.config.set("base_wcid_ranges", cleaned)

            self.config.save()
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ── File Operations ────────────────────────────────────────────────────────

    def _update_event(self, event: str, message: str, current: int, total: int):
        """Push an auto-updater progress event to the UI (update_progress)."""
        if self._window:
            import json as _json
            payload = _json.dumps({
                "event":   event,
                "message": message,
                "current": current,
                "total":   total,
            })
            self._window.evaluate_js(
                f"window.dispatchEvent(new CustomEvent('update_progress',{{detail:{payload}}}))"
            )

    def download_and_install_update(self, download_url: str) -> dict:
        """
        Download the new release zip, extract it, write a batch installer to
        TEMP, then use Win32 ShellExecuteW("runas") to launch it elevated and
        exit the current process so the batch can overwrite the running exe.

        Previous approaches failed because:
        - PowerShell -NonInteractive blocks UAC dialogs entirely
        - DETACHED_PROCESS disconnects from the desktop session UAC needs
        - The copy-success check used exe existence (always true) not a new file
        The fix uses ctypes ShellExecuteW which is the native Win32 elevation
        path — reliable from PyInstaller bundles, no PowerShell dependency.
        """
        import urllib.request, zipfile, shutil, sys, os, subprocess, threading, time
        from pathlib import Path

        if not download_url:
            return {"success": False, "error": "No download URL provided"}

        try:
            # ── Paths ─────────────────────────────────────────────────────────
            if hasattr(sys, "_MEIPASS"):
                install_root = Path(sys.executable).parent
                exe_path     = Path(sys.executable)
            else:
                install_root = Path(__file__).parent.parent
                exe_path     = Path(sys.executable)

            tmp_zip  = Path(os.environ.get("TEMP", str(Path.home()))) / "ACEForge_update.zip"
            tmp_dir  = Path(os.environ.get("TEMP", str(Path.home()))) / "ACEForge_update_extract"
            bat_path = Path(os.environ.get("TEMP", str(Path.home()))) / "aceforge_update.bat"
            log_path = Path(os.environ.get("TEMP", str(Path.home()))) / "aceforge_update.log"

            # ── Download ──────────────────────────────────────────────────────
            self._update_event("download_start", "Downloading update...", 0, 0)

            def on_progress(block, block_size, total):
                if total > 0:
                    pct = min(100, int(block * block_size * 100 / total))
                    mb  = round(block * block_size / 1024 / 1024, 1)
                    mbt = round(total / 1024 / 1024, 1)
                    self._update_event("download_progress",
                        "Downloading update... {} MB / {} MB".format(mb, mbt), pct, 100)

            urllib.request.urlretrieve(download_url, str(tmp_zip), on_progress)
            self._update_event("download_done", "Download complete. Preparing installer...", 100, 100)

            # ── Extract ───────────────────────────────────────────────────────
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                zf.extractall(tmp_dir)
            tmp_zip.unlink(missing_ok=True)

            # Release zip is flat (ACEForge.exe, README.md, VERSION.txt at root).
            # If exactly one subdirectory exists (source zip layout), use it.
            subdirs = [tmp_dir / d for d in os.listdir(tmp_dir)
                       if (tmp_dir / d).is_dir()]
            src_root = subdirs[0] if len(subdirs) == 1 else tmp_dir

            # ── Verify the exe is in src_root before writing the bat ──────────
            src_exe = src_root / exe_path.name
            if not src_exe.exists():
                # Try one level deeper
                deeper = [src_root / d / exe_path.name
                          for d in os.listdir(src_root)
                          if (src_root / d).is_dir()]
                found  = [p for p in deeper if p.exists()]
                if found:
                    src_root = found[0].parent
                else:
                    return {"success": False,
                            "error": "Could not find {} in downloaded zip.".format(exe_path.name)}

            # ── Write batch script ────────────────────────────────────────────
            pid       = os.getpid()
            install_q = str(install_root).replace("/", "\\")
            src_q     = str(src_root).replace("/", "\\")
            tmp_dir_q = str(tmp_dir).replace("/", "\\")
            exe_q     = str(exe_path).replace("/", "\\")
            log_q     = str(log_path).replace("/", "\\")

            lines = []
            lines.append("@echo off")
            lines.append("setlocal enabledelayedexpansion")
            lines.append('echo [%TIME%] ACEForge updater started >> "{}"'.format(log_q))
            lines.append('echo [%TIME%] PID to wait for: {} >> "{}"'.format(pid, log_q))
            lines.append('echo [%TIME%] Source: {} >> "{}"'.format(src_q, log_q))
            lines.append('echo [%TIME%] Destination: {} >> "{}"'.format(install_q, log_q))

            # Wait for the PID to exit
            lines.append(":waitpid")
            lines.append('tasklist /FI "PID eq {}" 2>NUL | find "{}" >NUL'.format(pid, pid))
            lines.append("if errorlevel 1 goto waitpiddone")
            lines.append("timeout /t 1 /nobreak >NUL")
            lines.append("goto waitpid")
            lines.append(":waitpiddone")
            lines.append('echo [%TIME%] PID {} gone >> "{}"'.format(pid, log_q))

            # Wait for image name to clear (PyInstaller bootloader cleanup)
            lines.append("timeout /t 2 /nobreak >NUL")
            lines.append(":waitimg")
            lines.append('tasklist /FI "IMAGENAME eq {}" 2>NUL | find /I "{}" >NUL'.format(
                exe_path.name, exe_path.name))
            lines.append("if errorlevel 1 goto waitimgdone")
            lines.append("timeout /t 1 /nobreak >NUL")
            lines.append("goto waitimg")
            lines.append(":waitimgdone")
            lines.append('echo [%TIME%] Image cleared >> "{}"'.format(log_q))

            # Copy — robocopy 0-7 = success/informational, 8+ = error
            lines.append("set TRIES=0")
            lines.append(":copyloop")
            lines.append("set /a TRIES+=1")
            lines.append('echo [%TIME%] Copy attempt %TRIES% >> "{}"'.format(log_q))
            lines.append('robocopy "{}" "{}" /E /IS /IT /IM /NFL /NDL /NJH /NJS'.format(
                src_q, install_q))
            lines.append("set RC=%ERRORLEVEL%")
            lines.append('echo [%TIME%] robocopy exit %RC% >> "{}"'.format(log_q))
            # robocopy 0-7 = ok
            lines.append("if %RC% LEQ 7 goto copydone")
            # robocopy failed — xcopy fallback
            lines.append('echo [%TIME%] robocopy failed, trying xcopy >> "{}"'.format(log_q))
            lines.append('xcopy /E /Y /I "{}\\*" "{}\\"\n'.format(src_q, install_q))
            lines.append(":copydone")

            # Verify: VERSION.txt is a new file that only lands after a real copy
            lines.append('if exist "{}\\VERSION.txt" goto verified'.format(install_q))
            lines.append("if %TRIES% GEQ 5 goto giveup")
            lines.append('echo [%TIME%] VERSION.txt not found, retry >> "{}"'.format(log_q))
            lines.append("timeout /t 2 /nobreak >NUL")
            lines.append("goto copyloop")

            lines.append(":giveup")
            lines.append('echo [%TIME%] Copy failed after 5 attempts >> "{}"'.format(log_q))
            lines.append("goto relaunch")

            lines.append(":verified")
            lines.append('echo [%TIME%] Copy verified OK >> "{}"'.format(log_q))

            # Relaunch then cleanup
            lines.append(":relaunch")
            lines.append('echo [%TIME%] Relaunching {} >> "{}"'.format(exe_path.name, log_q))
            lines.append('start "" "{}"'.format(exe_q))
            lines.append('rd /s /q "{}" 2>NUL'.format(tmp_dir_q))
            lines.append('del "%~f0"')

            bat_text = "\r\n".join(lines)
            bat_path.write_text(
                bat_text.encode("ascii", errors="replace").decode("ascii"),
                encoding="ascii"
            )

            # ── Signal UI ─────────────────────────────────────────────────────
            self._update_event("download_done",
                "Update downloaded. ACEForge will now close and restart with the new version.",
                100, 100)

            # ── Launch batch + exit ───────────────────────────────────────────
            # Use Win32 ShellExecuteW with "runas" verb for elevation.
            # This is the native Windows UAC path — works from PyInstaller
            # bundles, doesn't need PowerShell, shows UAC on the correct desktop.
            # SW_HIDE = 0 keeps the cmd window hidden.
            #
            # If already elevated (ran as admin), ShellExecuteW("runas") still
            # works — it just skips the UAC prompt.
            #
            # We use a non-daemon thread so the thread survives even if the
            # webview main thread exits before the sleep finishes.
            def _launch_and_exit():
                time.sleep(0.8)  # let the UI event render
                try:
                    import ctypes
                    SW_HIDE = 0
                    ctypes.windll.shell32.ShellExecuteW(
                        None,           # hwnd
                        "runas",        # verb — triggers UAC elevation
                        "cmd.exe",      # file
                        '/c "{}"'.format(str(bat_path)),  # params
                        None,           # working dir (use cwd)
                        SW_HIDE,        # nShowCmd — hidden window
                    )
                except Exception:
                    # ctypes not available or not on Windows — fall back to
                    # plain subprocess (no elevation, may fail on Program Files)
                    subprocess.Popen(
                        ["cmd.exe", "/c", str(bat_path)],
                        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                    )
                time.sleep(0.3)
                os._exit(0)

            # daemon=False: thread survives main thread exit
            t = threading.Thread(target=_launch_and_exit, daemon=False)
            t.start()
            return {"success": True, "message": "Update ready. Restarting..."}

        except Exception as e:
            return {"success": False, "error": str(e)}

    def open_url(self, url: str) -> dict:
        """Open a URL in the system default browser."""
        import webbrowser
        webbrowser.open(url)
        return {"success": True}

    def open_output_folder(self) -> dict:
        try:
            path = self.config.output_dir or str(
                Path.home() / "Documents" / "ACEForge" / "output"
            )
            Path(path).mkdir(parents=True, exist_ok=True)
            os.startfile(path)
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ── Emote Script Post-Processor ───────────────────────────────────────────

    APP_VERSION = "0.3.09"

    def get_version(self) -> str:
        """
        Return the running version. Prefers VERSION.txt next to the exe so the
        version display updates immediately after an auto-update overwrites the
        file — no recompile needed. Falls back to the hardcoded APP_VERSION if
        VERSION.txt is absent (dev mode, first run before any update).
        """
        import sys
        from pathlib import Path

        try:
            if hasattr(sys, "_MEIPASS"):
                # PyInstaller onefile: exe lives at sys.executable
                ver_file = Path(sys.executable).parent / "VERSION.txt"
            else:
                # Dev mode: look next to the repo root
                ver_file = Path(__file__).parent.parent / "VERSION.txt"

            if ver_file.exists():
                first_line = ver_file.read_text(encoding="utf-8").splitlines()[0]
                # Expected: "ACEForge v1.2.3"
                token = first_line.strip().split()[-1].lstrip("vV")
                if token and all(c.isdigit() or c == "." for c in token):
                    return token
        except Exception:
            pass

        return self.APP_VERSION

    def get_seen_update_version(self) -> str:
        """Return the last update version the user was notified about.
        Stored in the config file (not localStorage) so it survives app updates."""
        return self.config.get("seen_update_version", "")

    def set_seen_update_version(self, version: str) -> dict:
        """Persist the dismissed update version so the user isn't re-notified
        about the same release on every launch."""
        try:
            self.config.set("seen_update_version", version)
            self.config.save()
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def check_for_update(self) -> dict:
        """Check GitHub releases for a newer version of ACEForge."""
        import urllib.request, json as _json
        try:
            url = "https://api.github.com/repos/shemtar-90/aceforge/releases/latest"
            req = urllib.request.Request(url,
                headers={"User-Agent": "ACEForge/" + self.APP_VERSION,
                         "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                data = _json.loads(r.read().decode())
            latest    = data.get("tag_name", "").lstrip("v")
            notes     = data.get("body", "")
            published = data.get("published_at", "")  # ISO timestamp e.g. "2025-06-22T10:00:00Z"
            assets    = data.get("assets", [])
            dl_url    = next((a["browser_download_url"] for a in assets
                              if a["name"].endswith(".zip")), "")

            def _ver(v):
                """
                Parse a version string into a comparable tuple of ints.
                Each segment is compared numerically so that e.g.
                (0,3,13) < (0,3,122) — but this means 0.3.13 reads as
                OLDER than 0.3.122.

                To handle non-monotonic version numbering (where the dev
                may reset or reuse segment values), we also accept a
                published_at ISO timestamp as a tiebreaker: if the latest
                release was published after the app was built, it wins
                regardless of version tuple ordering.
                """
                try:
                    return tuple(int(x) for x in str(v).split("."))
                except Exception:
                    return (0,)

            current     = self.get_version()
            ver_newer   = bool(latest) and _ver(latest) > _ver(current)

            # Fallback: if tag-based comparison says "not newer", check the
            # release publish date against the build date from VERSION.txt.
            # This covers cases where version numbering is non-monotonic
            # (e.g. 0.3.13 released after 0.3.122).
            date_newer = False
            if not ver_newer and published:
                try:
                    import sys
                    from pathlib import Path
                    if hasattr(sys, "_MEIPASS"):
                        ver_file = Path(sys.executable).parent / "VERSION.txt"
                    else:
                        ver_file = Path(__file__).parent.parent / "VERSION.txt"
                    if ver_file.exists():
                        lines = ver_file.read_text(encoding="utf-8").splitlines()
                        # VERSION.txt line 2: "Built: 2025-06-22 10:00 UTC"
                        built_line = next((l for l in lines if l.startswith("Built:")), "")
                        built_str  = built_line.replace("Built:", "").strip().replace(" UTC", "Z").replace(" ", "T")
                        if built_str and published > built_str:
                            date_newer = True
                except Exception:
                    pass

            has_update = ver_newer or date_newer
            return {"has_update": has_update,
                    "latest_version": latest,
                    "current_version": current,
                    "release_notes": notes,
                    "download_url": dl_url}
        except Exception as e:
            return {"has_update": False, "error": str(e),
                    "current_version": self.get_version()}
