"""ACEForge SavedMixin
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


class SavedMixin:
    @staticmethod
    def _detect_sql_type(sql: str) -> str:
        """Classify an SQL file by its primary target table so it can be routed
        to the matching per-type output directory. Mirrors the JS
        _detectSQLFileType — DELETE FROM is the reliable first-line indicator."""
        s = sql or ""
        if re.search(r"DELETE FROM `?quest`?", s, re.I):
            return "quest"
        if re.search(r"DELETE FROM `?event`?", s, re.I):
            return "event"
        if re.search(r"DELETE FROM `?recipe`?", s, re.I) or \
           re.search(r"INSERT INTO `?recipe`?\b", s, re.I) or \
           re.search(r"INSERT INTO `?cook_book`?", s, re.I):
            return "recipe"
        return "weenie"  # default: creatures, NPCs, items, gear, quest-flag weenies

    @staticmethod
    def _extract_wcid(sql: str):
        """Pull the weenie WCID from SQL — DELETE header first, then the
        weenie INSERT. Returns int or None."""
        m = re.search(r"DELETE\s+FROM\s+`?weenie`?\s+WHERE\s+`?class_Id`?\s*=\s*(\d+)", sql, re.I)
        if not m:
            m = re.search(r"INSERT\s+INTO\s+`?weenie`?\s*\([^)]*\)\s*VALUES\s*\(\s*(\d+)", sql, re.I)
        return int(m.group(1)) if m else None

    def _folder_token_to_dir(self, token: str) -> str:
        """Resolve a base-WCID-range folder value to a directory path.
        '' = unset, 'default' = main output dir, 'weenie'/'recipe'/'quest'/
        'event' = that type's configured dir, anything else = custom path."""
        t = str(token or "").strip()
        if not t:
            return ""
        if t == "default":
            return str(self.config.output_dir or "").strip()
        if t in ("weenie", "recipe", "quest", "event"):
            return str(self.config.output_dir_for(t) or "").strip()
        return t

    def _range_folder_for_wcid(self, wcid: int) -> str:
        """Return the configured output dir for the base WCID range containing
        wcid, or '' if no range matches or the matching range has no folder.
        Generators use their creature's WCID with a leading 1 (+1000000), so
        an unmatched 1xxxxxx WCID retries as xxxxxx — the generator file then
        lands in the same folder as the creature it spawns."""
        candidates = [wcid]
        if wcid > 1000000:
            candidates.append(wcid - 1000000)
        for w in candidates:
            for r in self.config.get_base_wcid_ranges():
                try:
                    if int(r.get("min")) <= w <= int(r.get("max")):
                        return self._folder_token_to_dir(r.get("folder"))
                except (TypeError, ValueError):
                    continue
        return ""

    def _resolve_output_dir(self, sql: str) -> str:
        """Pick the output directory for a piece of SQL, creating it if needed.
        Weenie files whose WCID falls in a base WCID range with a folder
        override go to that folder; everything else routes by file type,
        falling back to the default output dir."""
        ftype = self._detect_sql_type(sql)
        output_dir = ""
        if ftype == "weenie":
            wcid = self._extract_wcid(sql)
            if wcid is not None:
                output_dir = self._range_folder_for_wcid(wcid)
        if not output_dir:
            output_dir = str(self.config.output_dir_for(ftype) or "").strip()
        if not output_dir:
            output_dir = str(Path.home() / "Documents" / "ACEForge" / "output")
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        return output_dir

    def save_sql(self, sql_text: str, wcid: int, name: str) -> dict:
        try:
            output_dir = self._resolve_output_dir(sql_text)
            out_path = Path(output_dir)
            out_path.mkdir(parents=True, exist_ok=True)

            safe_name = name.lower().replace(" ", "_").replace("'", "")[:40]
            # If name is already a .sql filename (from import), use it directly
            if name.lower().endswith('.sql'):
                filename = name
            else:
                filename = f"{wcid} {name}.sql"
            fpath     = out_path / filename
            fpath.write_text(sql_text, encoding="utf-8")
            self._saved_index_built = False   # invalidate saved-item index
            return {"success": True, "path": str(fpath), "filename": filename}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ── Searchable saved-item index ────────────────────────────────────────────
    # Weenie types that are NOT items and must never appear in the index.

    _SAVED_SKIP_TYPES = {10, 12}   # 10=Creature, 12=Vendor/NPC

    _SAVED_TYPE_LABEL = {
        1: "Item", 2: "Armor/Clothing", 3: "Weapon", 4: "Ammo", 6: "Weapon",
        8: "Book", 9: "Coin", 18: "Food", 19: "Door", 20: "Chest", 21: "Container",
        22: "Key", 25: "Lifestone", 34: "Scroll", 35: "Caster", 37: "ManaStone",
        38: "Gem", 51: "Stackable",
    }

    def _saved_index_dirs(self):
        dirs, seen = [], set()
        for d in ([self.config.output_dir] +
                  [self.config.get(k, "") for k in (
                      "weenie_output_dir", "recipe_output_dir",
                      "quest_output_dir", "event_output_dir")] +
                  [self._folder_token_to_dir(r.get("folder"))
                   for r in self.config.get_base_wcid_ranges()]):
            d = str(d or "").strip()
            if d and d not in seen:
                seen.add(d); dirs.append(Path(d))
        if not dirs:
            dirs.append(Path.home() / "Documents" / "ACEForge" / "output")
        return dirs

    def _parse_saved_item(self, text: str, filename: str):
        """Extract an indexable item from one SQL file, or None if it isn't an
        item weenie (creature/NPC/generator/quest files are skipped)."""
        m = re.search(r"INSERT\s+INTO\s+`?weenie`?\s*\([^)]*\)\s*VALUES\s*"
                      r"\(\s*(\d+)\s*,\s*'([^']*)'\s*,\s*(\d+)", text, re.I)
        if not m:
            return None
        wtype = int(m.group(3))
        if wtype in self._SAVED_SKIP_TYPES:
            return None
        if re.search(r"weenie_properties_generator", text, re.I):
            return None   # generator weenie, not a referenceable item
        wcid, class_name = int(m.group(1)), m.group(2)
        name = class_name
        nm = re.search(r"weenie_properties_string`[^;]*?VALUES\s*\(\s*\d+\s*,\s*1\s*,\s*'([^']*)'",
                       text, re.I | re.S)
        if nm and nm.group(1).strip():
            name = nm.group(1)
        return {"wcid": wcid, "name": name, "class_name": class_name,
                "type": wtype, "type_label": self._SAVED_TYPE_LABEL.get(wtype, f"Type {wtype}"),
                "file": filename}

    def _build_saved_index(self):
        idx = {}
        for d in self._saved_index_dirs():
            try:
                if not d.exists():
                    continue
                for f in d.glob("*.sql"):
                    try:
                        it = self._parse_saved_item(
                            f.read_text(encoding="utf-8", errors="ignore"), f.name)
                        if it:
                            idx[it["wcid"]] = it   # dedupe by wcid, newest wins
                    except Exception:
                        continue
            except Exception:
                continue
        self._saved_index = list(idx.values())
        self._saved_index_built = True
        return self._saved_index

    def search_saved_items(self, query: str = "", limit: int = 40) -> dict:
        """Search items previously saved to the output folder(s) by WCID or name.
        Only weapons/armor/clothing/jewelry/items are indexed (no creatures/NPCs)."""
        try:
            if not self._saved_index_built:
                self._build_saved_index()
            q = str(query or "").strip().lower()
            items = self._saved_index
            if q:
                items = [it for it in items
                         if q in str(it["wcid"]) or q in it["name"].lower()
                         or q in it["class_name"].lower()]
            items = sorted(items, key=lambda it: it["name"].lower())[:int(limit or 40)]
            return {"items": items, "total": len(self._saved_index)}
        except Exception as e:
            return {"items": [], "error": str(e)}

    def rescan_saved_items(self) -> dict:
        """Force a rescan of the output folders and return the item count."""
        self._build_saved_index()
        return {"count": len(self._saved_index)}

    # ── Emote Parser ──────────────────────────────────────────────────────────

    def _save_single_file(self, content: str, suggested_name: str) -> dict:
        """Save one SQL file immediately, routed to the per-type output dir.
        Used by QuestForge's per-file save so quest-flag files land in the
        Quest directory while the creature/item weenies they spawn land in the
        Weenie directory (each file classified by its own content)."""
        try:
            output_dir = self._resolve_output_dir(content)
            written = parse_and_save_files(content, output_dir, subfolder="",
                                           dir_for_content=self._resolve_output_dir)
            if not written:
                # Fallback: save with suggested name
                from aceforge.sql_parser import sanitize_filename, clean_sql
                fname = sanitize_filename(suggested_name)
                fpath = Path(output_dir) / fname
                fpath.write_text(clean_sql(content), encoding="utf-8")
                written = [str(fpath)]
            self._saved_index_built = False   # invalidate saved-item index
            return {
                "success": True,
                "files": [os.path.basename(f) for f in written],
                "folder": os.path.dirname(written[0]) if written else output_dir,
            }
        except Exception as e:
            import traceback
            print(f"[SAVE] error: {traceback.format_exc()}", flush=True)
            return {"success": False, "error": str(e)}


    # ── Content Libraries ─────────────────────────────────────────────────────

    def import_sql(self) -> dict:
        """Open a file dialog and return SQL file content for import into the builder.
        Uses pywebview native dialog (works in both dev and EXE mode)."""
        from pathlib import Path
        try:
            if self._window is None:
                return {"error": "Window not ready — call set_window() first."}
            result = self._window.create_file_dialog(
                dialog_type=10,          # OPEN_DIALOG
                allow_multiple=False,
                file_types=("SQL Files (*.sql)", "All Files (*.*)")
            )
            if not result:
                return {"cancelled": True}
            path = result[0] if isinstance(result, (list, tuple)) else result
        except Exception as e:
            # Fallback: tkinter (dev mode without pywebview window)
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk(); root.withdraw()
                path = filedialog.askopenfilename(
                    title="Import SQL File",
                    filetypes=[("SQL files", "*.sql"), ("All files", "*.*")]
                )
                root.destroy()
                if not path:
                    return {"cancelled": True}
            except Exception as e2:
                return {"error": f"File dialog unavailable: {e2}"}
        if not path:
            return {"cancelled": True}
        try:
            content = Path(path).read_text(encoding='utf-8', errors='ignore')
            return {
                "path": str(path),
                "filename": Path(path).name,
                "content": content,
                "size": len(content),
            }
        except Exception as e:
            return {"error": str(e)}

    def import_sql_multi(self) -> dict:
        """Open a multi-select file dialog and return the content of every chosen
        SQL file. Used by GearForge to bulk-import items for editing.
        Returns {"files": [{"filename", "path", "content"}], "cancelled"?}."""
        from pathlib import Path
        paths = []
        try:
            if self._window is None:
                return {"error": "Window not ready — call set_window() first."}
            result = self._window.create_file_dialog(
                dialog_type=10,          # OPEN_DIALOG
                allow_multiple=True,
                file_types=("SQL Files (*.sql)", "All Files (*.*)")
            )
            if not result:
                return {"cancelled": True}
            paths = list(result) if isinstance(result, (list, tuple)) else [result]
        except Exception:
            # Fallback: tkinter (dev mode without a pywebview window)
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk(); root.withdraw()
                chosen = filedialog.askopenfilenames(
                    title="Import SQL Files",
                    filetypes=[("SQL files", "*.sql"), ("All files", "*.*")]
                )
                root.destroy()
                paths = list(chosen)
                if not paths:
                    return {"cancelled": True}
            except Exception as e2:
                return {"error": f"File dialog unavailable: {e2}"}
        if not paths:
            return {"cancelled": True}
        files = []
        for p in paths:
            try:
                files.append({
                    "path": str(p),
                    "filename": Path(p).name,
                    "content": Path(p).read_text(encoding="utf-8", errors="ignore"),
                })
            except Exception as e:
                files.append({"path": str(p), "filename": Path(p).name,
                              "content": "", "error": str(e)})
        return {"files": files}

    def browse_folder(self) -> dict:
        """Open a native folder-selection dialog and return the chosen path.
        Used by the Settings output-directory 'Browse' buttons.
        Returns {"path": str} | {"cancelled": True} | {"error": str}."""
        from pathlib import Path
        try:
            if self._window is None:
                return {"error": "Window not ready — call set_window() first."}
            result = self._window.create_file_dialog(dialog_type=20)  # FOLDER_DIALOG
            if not result:
                return {"cancelled": True}
            path = result[0] if isinstance(result, (list, tuple)) else result
            return {"path": str(path)}
        except Exception:
            # Fallback: tkinter (dev mode without a pywebview window)
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk(); root.withdraw()
                path = filedialog.askdirectory(title="Select Output Folder")
                root.destroy()
                if not path:
                    return {"cancelled": True}
                return {"path": str(path)}
            except Exception as e2:
                return {"error": f"Folder dialog unavailable: {e2}"}

    # ── Quest Templates ──────────────────────────────────────────────────
