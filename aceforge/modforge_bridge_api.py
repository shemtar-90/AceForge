"""ACEForge ModForgeBridgeMixin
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


class ModForgeBridgeMixin:
    def modforge_is_enabled(self) -> dict:
        """Whether the ModForge tab should be shown at all."""
        try:
            return {"enabled": bool(self.config.get("modforge_enabled", False))}
        except Exception as e:
            return {"enabled": False, "error": str(e)}

    def modforge_set_enabled(self, on: bool) -> dict:
        """Show or hide the ModForge tab, persisted to config (Ctrl+Alt+M)."""
        try:
            self.config.set("modforge_enabled", bool(on))
            self.config.save()
            return {"enabled": bool(on)}
        except Exception as e:
            return {"error": str(e)}

    def modforge_detect_server(self, server_dir: str = "") -> dict:
        """Identify an ACE server folder, remembering it on success."""
        try:
            from .modforge import detect_server, ModForgeError
            server_dir = (server_dir or self.config.get("modforge_server_dir", "")).strip()
            if not server_dir:
                return {"error": "Choose your ACE server folder first."}
            try:
                info = detect_server(server_dir)
            except ModForgeError as e:
                return {"error": str(e)}
            # Persist the corrected path, not what the user typed — detect_server
            # accepts the parent folder and resolves it to the real server dir.
            self.config.set("modforge_server_dir", info.server_dir)
            self.config.save()
            return info.to_dict()
        except Exception as e:
            return {"error": str(e)}

    def modforge_get_state(self) -> dict:
        """Everything the tab needs on open: catalog, saved config, defaults."""
        try:
            from .modforge import load_catalog, list_variants, load_features
            out_dir = self.config.get("modforge_output_dir", "") or str(
                Path.home() / "Downloads")
            return {
                "catalog": load_catalog(),
                "variants": list_variants(),
                "features": load_features(),
                "server_dir": self.config.get("modforge_server_dir", ""),
                "output_dir": out_dir,
                "settings": self.config.get("modforge_settings", None),
                "mod_name": self.config.get("modforge_mod_name", ""),
                "flavor": self.config.get("modforge_flavor", ""),
                "author": self.config.get("author", ""),
            }
        except Exception as e:
            return {"error": str(e)}

    def modforge_validate(self, settings: dict) -> dict:
        """Check a config without writing anything."""
        try:
            from .modforge import validate_settings
            problems = validate_settings(settings or {})
            return {
                "problems": problems,
                "ok": not any(p["level"] == "error" for p in problems),
            }
        except Exception as e:
            return {"error": str(e)}

    def modforge_emit(self, payload: dict) -> dict:
        """Validate, then write the drop-in mod folder and zip."""
        try:
            from .modforge import emit_mod, detect_server, ModForgeError

            payload = payload or {}
            settings = payload.get("settings") or {}

            out_dir = (payload.get("output_dir") or "").strip() or str(
                Path.home() / "Downloads")

            flavor = (payload.get("flavor") or "").strip()
            if not flavor:
                server_dir = self.config.get("modforge_server_dir", "")
                if not server_dir:
                    return {"error": "Detect your ACE server first so ModForge "
                                     "knows which build to produce."}
                try:
                    flavor = detect_server(server_dir).flavor
                except ModForgeError as e:
                    return {"error": str(e)}

            result = emit_mod(
                settings, out_dir, flavor,
                mod_name=payload.get("mod_name", ""),
                author=payload.get("author") or self.config.get("author", ""),
                description=payload.get("description", ""),
            )

            # Remember the work even when emission failed validation, so a user
            # never loses a config by hitting Build too early.
            self.config.set("modforge_settings", settings)
            self.config.set("modforge_output_dir", out_dir)
            self.config.set("modforge_mod_name", payload.get("mod_name", ""))
            self.config.set("modforge_flavor", flavor)
            self.config.save()
            return result
        except Exception as e:
            return {"error": str(e)}

    def modforge_open_folder(self, path: str = "") -> dict:
        """Reveal an emitted mod folder in Explorer."""
        try:
            target = Path(path or self.config.get("modforge_output_dir", ""))
            if not target.exists():
                return {"error": f"Folder not found: {target}"}
            os.startfile(str(target))  # noqa: S606 - Windows shell open
            return {"ok": True}
        except Exception as e:
            return {"error": str(e)}

    def modforge_search_items(self, query: str = "", limit: int = 40) -> dict:
        """Search weenies for the ModForge item picker.

        Merges two sources so a user can bank retail content and their own
        creations from one box:
          - end-of-retail weenies from web/weenie_names.json (11,966 entries)
          - anything they have saved to their output folders (the same index the
            gear tools use)

        Custom entries are listed first: if someone made their own weenie they
        almost certainly mean that one, and a bare WCID match should not bury it
        under a retail name.
        """
        try:
            q = str(query or "").strip().lower()
            limit = max(1, min(int(limit or 40), 200))
            results = []

            # --- the user's own files ---
            try:
                saved = self.search_saved_items(q, limit)
                for it in saved.get("items", []):
                    results.append({
                        "wcid": it["wcid"],
                        "name": it["name"],
                        "category": it.get("type_label", "Custom"),
                        "source": "custom",
                    })
            except Exception:
                pass          # a bad output folder must not break retail search

            # --- end-of-retail ---
            for row in self._modforge_retail_weenies():
                if len(results) >= limit * 2:
                    break
                wcid, name, category = row[0], row[1], row[2] if len(row) > 2 else ""
                if q and q not in str(wcid) and q not in name.lower() \
                        and q not in str(category).lower():
                    continue
                results.append({"wcid": wcid, "name": name,
                                "category": category, "source": "retail"})

            return {"items": results[:limit], "query": q}
        except Exception as e:
            return {"items": [], "error": str(e)}

    def _modforge_retail_weenies(self) -> list:
        """Cached [[wcid, name, category], ...] from web/weenie_names.json."""
        cached = getattr(self, "_mf_weenies", None)
        if cached is None:
            try:
                path = self._gear_resolve_web_path("weenie_names.json")
                with open(path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
            except Exception:
                cached = []
            self._mf_weenies = cached
        return cached
