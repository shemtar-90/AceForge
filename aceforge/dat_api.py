"""ACEForge DatMixin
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


class DatMixin:
    _DAT_FILES = {
        "portal":  ("client_portal.dat",        "portal_dat"),
        "cell":    ("client_cell_1.dat",         "cell_dat"),
        "highres": ("client_highres.dat",        "highres_dat"),
        "local":   ("client_local_English.dat",  "local_dat"),
    }

    def _dat_search_folders(self) -> list:
        """Conventional local folders that may hold the DAT set, most-likely
        first. Includes the OneDrive-redirected Documents (Known-Folder-Move)
        and a real client install, which is the canonical retail set."""
        repo_root = Path(__file__).resolve().parent.parent
        folders = [
            repo_root / "dat",
            repo_root / "DAT Files",
            Path.home() / "Documents" / "DAT Files",
            Path.home() / "Documents" / "DAT",
            Path.home() / "Desktop" / "DAT Files",
        ]
        onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
        if onedrive:
            folders.insert(0, Path(onedrive) / "Documents" / "DAT Files")
        # A client install is the authoritative retail set — prefer it over
        # loose copies, which are easy to end up with several of.
        for drive in ("C:", "D:", "E:"):
            folders.insert(0, Path(f"{drive}/Turbine/Asheron's Call"))
        # An explicitly chosen DAT folder (e.g. a custom set built in ACME)
        # outranks every convention.
        chosen = self.config.get("dat_folder", "")
        if chosen:
            folders.insert(0, Path(chosen))
        # Highest priority: the folder of a DAT file already configured on
        # start (Settings → Browse stores only client_portal.dat). Every file
        # of a set lives in one folder, so the sibling cell/local/highres sit
        # right next to it — without this, a set in a non-conventional folder
        # (a custom ACME build, or any path not in the list above) is searched
        # for on every call and never found, instead of just using the folder
        # the user already pointed us at.
        for _name, cfg_key in self._DAT_FILES.values():
            configured = self.config.get(cfg_key, "")
            if configured:
                parent = Path(configured).parent
                if parent not in folders:
                    folders.insert(0, parent)
        return folders

    def _resolve_dat(self, which: str = "portal") -> str:
        """Return a usable path for one of the client DAT files.

        Prefers the path configured via Settings, else auto-discovers the file
        in conventional local folders and caches the hit back to config. Every
        folder here is gitignored or outside the repo, so the copyrighted DATs
        (~1.3GB for the full set) are never committed.
        """
        filename, cfg_key = self._DAT_FILES.get(which, self._DAT_FILES["portal"])
        configured = self.config.get(cfg_key, "")
        if configured and Path(configured).exists():
            return configured
        for folder in self._dat_search_folders():
            f = folder / filename
            if f.exists():
                self.config.set(cfg_key, str(f))
                self.config.save()
                return str(f)
        return configured

    def _resolve_portal_dat(self) -> str:
        """Back-compat shim — the 3D preview resolves the portal DAT."""
        return self._resolve_dat("portal")

    def get_dat_status(self) -> dict:
        """Discovery status for the whole DAT set — {key: {configured, path}}."""
        out = {}
        for which, (filename, cfg_key) in self._DAT_FILES.items():
            path = self._resolve_dat(which)
            out[which] = {"filename": filename,
                          "path": path,
                          "configured": bool(path and Path(path).exists())}
        return out

    def browse_portal_dat(self) -> dict:
        """Open a file dialog for the user to locate client_portal.dat."""
        try:
            if self._window is None:
                return {"error": "Window not ready"}
            result = self._window.create_file_dialog(
                dialog_type=10,
                allow_multiple=False,
                file_types=("DAT Files (*.dat)", "All Files (*.*)")
            )
            if not result:
                return {"cancelled": True}
            path = result[0] if isinstance(result, (list, tuple)) else result
            return {"path": str(path)}
        except Exception:
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk(); root.withdraw()
                path = filedialog.askopenfilename(
                    title="Select client_portal.dat",
                    filetypes=[("DAT files", "*.dat"), ("All files", "*.*")]
                )
                root.destroy()
                if not path:
                    return {"cancelled": True}
                return {"path": str(path)}
            except Exception as e2:
                return {"error": str(e2)}

    def set_portal_dat(self, path: str) -> dict:
        """Save the client_portal.dat path to config and verify it opens."""
        try:
            from aceforge.dat_loader import DatDatabase, close_shared_dbs
            db = DatDatabase(path)
            n  = len(db.files_by_type(0x02))
            db.close()
            close_shared_dbs()   # drop any shared handle to the previous DAT
            self.config.set("portal_dat", path)
            self.config.save()
            return {"success": True, "setup_count": n}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_portal_dat_status(self) -> dict:
        """Return the configured DAT path and whether it's valid."""
        path = self._resolve_portal_dat()
        if not path:
            return {"configured": False, "path": ""}
        from pathlib import Path
        exists = Path(path).exists()
        return {"configured": exists, "path": path}

    def get_model_glb(self, setup_id_hex: str, clothing_id_hex: str = "",
                      motion_id_hex: str = "", palette_template: str = "",
                      shade: str = "") -> dict:
        """
        Return a base64-encoded GLB for the given Setup DID (as hex string).
        Uses the cache — extracts from DAT on first request, cached thereafter.
        clothing_id_hex: optional ClothingBase DID (0x10xxxxxx) — armor/clothing
        weenies point their Setup at base body parts; the clothing table swaps
        in the armor models/textures.
        motion_id_hex: optional MotionTable DID (0x09xxxxxx) — bakes the default
        idle animation into the GLB so the viewer can play it.
        Result: {success, data_b64} or {success: False, error}
        """
        import base64, traceback

        def _parse_did(raw):
            # DIDs may be hex ("0x02000001") or decimal ("33554433"). Auto-
            # detect by the 0x prefix rather than assuming base-16.
            s = str(raw).strip()
            if not s:
                return 0
            return int(s, 16) if s.lower().startswith("0x") else int(s, 10)

        try:
            setup_id = _parse_did(setup_id_hex)
        except (ValueError, TypeError):
            return {"success": False, "error": "Invalid setup ID"}
        try:
            clothing_id = _parse_did(clothing_id_hex)
        except (ValueError, TypeError):
            clothing_id = 0
        try:
            motion_id = _parse_did(motion_id_hex)
        except (ValueError, TypeError):
            motion_id = 0
        # Only ClothingTable (0x10) / MotionTable (0x09) DIDs make sense here
        if clothing_id and (clothing_id >> 24) != 0x10:
            clothing_id = 0
        if motion_id and (motion_id >> 24) != 0x09:
            motion_id = 0
        # PaletteTemplate int + Shade float drive the clothing dye subpalettes
        try:
            pal_tpl = int(str(palette_template).strip() or "0")
        except (ValueError, TypeError):
            pal_tpl = 0
        try:
            shade_f = float(str(shade).strip() or "0")
        except (ValueError, TypeError):
            shade_f = 0.0
        shade_f = min(max(shade_f, 0.0), 1.0)

        from aceforge.dat_loader import (cached_glb_path, get_shared_db,
                                          get_or_export_glb, export_setup_glb,
                                          parse_setup, parse_gfxobj)
        from pathlib import Path

        cached = cached_glb_path(setup_id, clothing_id, motion_id, pal_tpl, shade_f)
        if cached.exists():
            return {"success": True,
                    "data_b64": base64.b64encode(cached.read_bytes()).decode()}

        path = self._resolve_portal_dat()
        if not path or not Path(path).exists():
            return {"success": False, "error": "client_portal.dat not configured"}

        try:
            db = get_shared_db(path)   # shared, already-indexed handle - never closed here

            # ── Diagnostics ───────────────────────────────────────────────────
            total_setups  = len(db.files_by_type(0x02))
            total_gfxobjs = len(db.files_by_type(0x01))
            in_index      = setup_id in db.entries
            # Include block_size — if wrong, all file reads produce garbage
            entry_info = ""
            if setup_id in db.entries:
                e = db.entries[setup_id]
                entry_info = f"entry: offset={e.file_offset} size={e.file_size}. "
            diag = (f"DAT indexed {len(db.entries)} total entries, "
                    f"{total_setups} setups (0x02), "
                    f"{total_gfxobjs} gfxobjs (0x01). "
                    f"block_size={db.block_size}. "
                    f"dat_type={db.dat_type}. "
                    f"0x{setup_id:08X} in index: {in_index}. "
                    f"{entry_info}")

            raw = db.read_file(setup_id)
            if raw is None:
                return {"success": False,
                        "error": f"Setup 0x{setup_id:08X} not found in DAT. {diag}"}

            setup = parse_setup(raw)
            if setup is None:
                return {"success": False,
                        "error": f"parse_setup returned None for 0x{setup_id:08X}. "
                                 f"Raw data: {len(raw)} bytes, first 32: {raw[:32].hex()}. {diag}"}

            if not setup.parts:
                return {"success": False,
                        "error": f"Setup 0x{setup_id:08X} has 0 parts. "
                                 f"Flags=0x{raw[4]:02X}{raw[5]:02X}{raw[6]:02X}{raw[7]:02X}. {diag}"}

            # Check first GfxObj
            first_gid = setup.parts[0].gfxobj_id
            gfx_raw   = db.read_file(first_gid)
            if gfx_raw is None:
                return {"success": False,
                        "error": f"GfxObj 0x{first_gid:08X} not found (first part of setup). "
                                 f"Setup has {len(setup.parts)} parts. {diag}"}

            try:
                gfx = parse_gfxobj(gfx_raw)
            except Exception as gfx_err:
                return {"success": False,
                        "error": f"parse_gfxobj error for 0x{first_gid:08X}: {gfx_err}. "
                                 f"Raw: {len(gfx_raw)} bytes, b8-64: {gfx_raw[8:64].hex()}"}
            if gfx is None:
                return {"success": False,
                        "error": f"parse_gfxobj returned None for 0x{first_gid:08X}. "
                                 f"Raw: {len(gfx_raw)} bytes, b8-64: {gfx_raw[8:64].hex()}"}

            gfx_diag = (f"GfxObj 0x{first_gid:08X}: "
                        f"{len(gfx.vertices)} verts, {len(gfx.polygons)} polys, "
                        f"{len(gfx.surfaces)} surfaces. ")
            # ── End diagnostics ───────────────────────────────────────────────

            glb_path = get_or_export_glb(db, setup_id, clothing_id, motion_id,
                                         pal_tpl, shade_f)
            if glb_path is None:
                return {"success": False,
                        "error": f"export_setup_glb returned None. {diag}{gfx_diag}"}
            glb_bytes = glb_path.read_bytes()
            return {"success": True,
                    "data_b64": base64.b64encode(glb_bytes).decode(),
                    "info": f"{len(setup.parts)} parts, {gfx_diag}glb={len(glb_bytes)}B"}
        except Exception as e:
            return {"success": False,
                    "error": f"Exception: {e}\n{traceback.format_exc()[-800:]}"}

    # ── Doll: wearable catalog ────────────────────────────────────────────
    # Only armor + clothing. Weapons are deliberately excluded: they hang off
    # attachment points rather than replacing body parts, so they need
    # different handling than a ClothingBase composite.

    def clear_model_cache(self) -> dict:
        """Delete all cached GLB files."""
        try:
            from aceforge.dat_loader import get_cache_dir
            d = get_cache_dir()
            count = 0
            for f in d.glob("*.glb"):
                f.unlink()
                count += 1
            return {"success": True, "deleted": count}
        except Exception as e:
            return {"success": False, "error": str(e)}
