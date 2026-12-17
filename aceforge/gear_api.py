"""ACEForge GearMixin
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


class GearMixin:
    _gear_data_cache = None

    def _gear_resolve_web_path(self, *parts) -> 'Path':
        """Find a file under aceforge/web/ in any of the places PyInstaller
        might put it — mirrors main.py's get_icon() candidate-search pattern,
        since a single hardcoded Path(__file__).parent guess does not
        reliably resolve inside a one-file PyInstaller bundle."""
        import sys
        candidates = []
        if hasattr(sys, "_MEIPASS"):
            base = Path(sys._MEIPASS)
            candidates += [
                base.joinpath("aceforge", "web", *parts),
                base.joinpath("web", *parts),
            ]
        here = Path(__file__).parent
        candidates += [
            here.joinpath("web", *parts),
            here.parent.joinpath("aceforge", "web", *parts),
        ]
        for p in candidates:
            if p.exists():
                return p
        return candidates[0]  # fall back to first candidate so the error message is informative

    def _gear_load_data(self):
        if self._gear_data_cache is not None:
            return self._gear_data_cache
        try:
            here = self._gear_resolve_web_path("gear_data", "gear_full.json")
            with open(here, encoding="utf-8") as f:
                raw = json.load(f)
            by_wcid = {}
            for records in raw.values():
                for r in records:
                    by_wcid[r["wcid"]] = r
            self._gear_data_cache = by_wcid
        except Exception:
            self._gear_data_cache = {}
        return self._gear_data_cache

    _gear_spell_names_cache = None

    def _gear_load_spell_names(self):
        if self._gear_spell_names_cache is not None:
            return self._gear_spell_names_cache
        try:
            here = self._gear_resolve_web_path("spells.json")
            with open(here, encoding="utf-8") as f:
                raw = json.load(f)
            self._gear_spell_names_cache = {row[0]: row[1] for row in raw}
        except Exception:
            self._gear_spell_names_cache = {}
        return self._gear_spell_names_cache

    _GEAR_ARMOR_PIECE_WORDS = [
        'Pair Of', 'Helm', 'Helmet', 'Coif', 'Basinet', 'Cowl', 'Kabuton',
        'Breastplate', 'Cuirass', 'Hauberk', 'Coat', 'Vestment', 'Jerkin', 'Vest', 'Jumpsuit',
        'Shirt', 'Robe', 'Pauldrons', 'Sleeves', 'Bracers', 'Vambraces', 'Gauntlets',
        'Girth', 'Leggings', 'Tassets', 'Greaves', 'Sollerets', 'Boots', 'Shoes', 'Sandals',
    ]

    _GEAR_WEAPON_PIECE_WORDS = [
        'Sword', 'Blade', 'Axe', 'Mace', 'Dagger', 'Spear', 'Staff', 'Stave', 'Fist', 'Lance',
        'Bow', 'Crossbow', 'Atlatl', 'Wand', 'Orb', 'Katar', 'Club', 'Scimitar', 'Kaskara',
        'Quarter Staff', 'War Staff', 'Greatblade', 'Two Handed Blade', 'Tachi', 'Balister',
        'Greatsword', 'Scepter',
    ]

    def _gear_piece_type_word(self, original_name: str) -> str:
        """Extract just the piece-type word (e.g. 'Bracers', 'Axe') from a
        full source item name, wherever it appears — armor piece words sit
        at the end ('Blackfire Shadow Bracers'), but weapon piece words can
        sit at the start ('Axe of the Quiddity') or end ('Acid Axe'). Falls
        back to the full original name if no known piece word is found, so
        a renamed item never ends up with an empty/blank name."""
        words = self._GEAR_ARMOR_PIECE_WORDS + self._GEAR_WEAPON_PIECE_WORDS
        for w in sorted(words, key=len, reverse=True):  # longest match first
            if re.search(r'\b' + re.escape(w) + r'\b', original_name, re.I):
                return w
        return original_name

    def generate_gear_items(self, wcids: list, options: dict) -> dict:
        """
        Clone one or more source armor/weapon weenies into structured,
        editable item data (NOT rendered SQL) — used by GearForge's new
        per-item editor flow. Returns each item's full int/bool/float/
        string/did/spells property dict, same shape as the source data,
        so every field is independently editable before Save.
        """
        try:
            data = self._gear_load_data()
            name_prefix = (options.get("name_prefix") or "").strip()
            start_wcid  = int(options.get("start_wcid") or 0)
            palette     = options.get("palette")
            shade       = options.get("shade")
            value       = options.get("value")
            stat_scale  = options.get("stat_scale")

            if not start_wcid:
                return {"success": False, "error": "Starting WCID is required.", "items": []}

            items = []
            next_wcid = start_wcid
            for src_wcid in wcids:
                src = data.get(int(src_wcid))
                if not src:
                    continue
                new_wcid = next_wcid
                next_wcid += 1
                orig_name = (src.get("string", {}).get("Name", {}) or {}).get("value", "Item")
                if name_prefix:
                    piece_word = self._gear_piece_type_word(orig_name)
                    new_name = f"{name_prefix} {piece_word}".strip()
                else:
                    new_name = orig_name
                item = self._gear_build_item(src, new_wcid, new_name,
                                              palette, shade, value, stat_scale)
                items.append(item)

            if not items:
                return {"success": False, "error": "No matching source items found.", "items": []}

            return {"success": True, "items": items, "error": None, "next_wcid": next_wcid}
        except Exception as e:
            import traceback
            return {"success": False, "error": str(e), "items": [],
                    "traceback": traceback.format_exc()}

    def render_gear_items_sql(self, items: list) -> dict:
        """
        Serialize a list of (possibly user-edited) structured item dicts —
        same shape as generate_gear_items returns — into final SQL. Called
        by Save, so whatever edits the user made in the per-item editor are
        what actually gets written out, not the original unedited clone.
        """
        try:
            blocks = [self._gear_render_item_sql(item) for item in items]
            return {"success": True, "sql": "\n".join(blocks), "error": None}
        except Exception as e:
            import traceback
            return {"success": False, "error": str(e), "sql": "",
                    "traceback": traceback.format_exc()}

    def _gear_build_item(self, source: dict, new_wcid: int, new_name: str,
                          palette, shade, value, stat_scale) -> dict:
        """Apply the standard GearForge overrides and return a structured,
        editable item dict (wcid/class_name/weenie_type/int/bool/float/
        string/did/spells) — the shared logic behind both the legacy
        one-shot SQL generator and the new structured item editor."""
        def deep_copy_props(props):
            return {k: dict(v) for k, v in props.items()}

        int_props = deep_copy_props(source.get("int", {}))
        if palette not in (None, ""):
            if "PaletteTemplate" in int_props:
                int_props["PaletteTemplate"]["value"] = str(palette)
            else:
                int_props["PaletteTemplate"] = {"type": 3, "value": str(palette)}
        if value not in (None, "") and "Value" in int_props:
            int_props["Value"]["value"] = str(value)
        if stat_scale not in (None, ""):
            if "ArmorLevel" in int_props:
                int_props["ArmorLevel"]["value"] = str(stat_scale)
            elif "Damage" in int_props:
                int_props["Damage"]["value"] = str(stat_scale)

        float_props = deep_copy_props(source.get("float", {}))
        if shade not in (None, ""):
            if "Shade" in float_props:
                float_props["Shade"]["value"] = str(shade)
            else:
                float_props["Shade"] = {"type": 12, "value": str(shade)}

        bool_props = deep_copy_props(source.get("bool", {}))
        string_props = deep_copy_props(source.get("string", {}))
        name_type = string_props.get("Name", {}).get("type", 1)
        string_props["Name"] = {"type": name_type, "value": new_name}
        did_props = deep_copy_props(source.get("did", {}))
        spells = []  # always start empty — user builds their own spellbook from scratch

        return {
            "wcid": new_wcid,
            # Which catalog weenie this was cloned from. The generated wcid is
            # brand new and absent from the catalog, so without this the Doll
            # can't re-dress (or re-generate) an already-generated set.
            "source_wcid": source.get("wcid"),
            "class_name": re.sub(r"[^a-zA-Z0-9]", "", new_name.lower())[:30] or f"item{new_wcid}",
            "weenie_type": source.get("weenie_type", 1),
            "int": int_props, "bool": bool_props, "float": float_props,
            "string": string_props, "did": did_props, "spells": spells,
        }

    def _gear_render_item_sql(self, item: dict) -> str:
        """Render one structured item dict (from _gear_build_item, possibly
        edited by the user afterward) into a complete weenie SQL block."""
        new_wcid = item["wcid"]

        def emit_block(table, props, fmt):
            if not props:
                return ""
            lines = [f"INSERT INTO `weenie_properties_{table}` (`object_Id`, `type`, `value`)"]
            rows = sorted(props.items(), key=lambda kv: kv[1]["type"])
            for i, (pname, p) in enumerate(rows):
                prefix = "VALUES " if i == 0 else "     , "
                trail = ";" if i == len(rows) - 1 else ""
                lines.append(f"{prefix}({new_wcid}, {p['type']}, {fmt(p['value'])}) /* {pname} */{trail}")
            return "\n".join(lines) + "\n"

        lines = [
            f"DELETE FROM `weenie` WHERE `class_Id` = {new_wcid};\n",
            "INSERT INTO `weenie` (`class_Id`, `class_Name`, `type`, `last_Modified`)",
            f"VALUES ({new_wcid}, '{item['class_name']}', {item.get('weenie_type', 1)}, '{__import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S')}');\n",
            emit_block("int", item.get("int", {}), lambda v: v),
            emit_block("bool", item.get("bool", {}), lambda v: v),
            emit_block("float", item.get("float", {}), lambda v: v),
            emit_block("string", item.get("string", {}), lambda v: "'" + str(v).replace("'", "''") + "'"),
            emit_block("d_i_d", item.get("did", {}), lambda v: v),
        ]
        spells = item.get("spells") or []
        if spells:
            spell_names = self._gear_load_spell_names()
            spell_lines = ["INSERT INTO `weenie_properties_spell_book` (`object_Id`, `spell`, `probability`)"]
            for i, sp in enumerate(spells):
                prefix = "VALUES " if i == 0 else "     , "
                trail = ";" if i == len(spells) - 1 else ""
                sp_name = spell_names.get(int(sp["spell_id"]), "")
                comment = f" /* {sp_name} */" if sp_name else ""
                spell_lines.append(f"{prefix}({new_wcid}, {sp['spell_id']}, {sp['probability']}){comment}{trail}")
            lines.append("\n".join(spell_lines))

        return "\n".join(l for l in lines if l)

    def generate_gear_set(self, wcids: list, options: dict) -> dict:
        """
        Clone one or more source armor/weapon weenies into new custom items.
        options: {name_prefix, start_wcid, palette, shade, value, stat_scale}
        Name/Palette/Shade/Value/ArmorLevel-or-Damage are user-editable;
        everything else (ValidLocations, resistances, Setup/Icon/
        PhysicsEffectTable/SoundTable DIDs, spellbook) copies verbatim so the
        clone looks and behaves like the source item.
        """
        try:
            data = self._gear_load_data()
            name_prefix = (options.get("name_prefix") or "").strip()
            start_wcid  = int(options.get("start_wcid") or 0)
            palette     = options.get("palette")
            shade       = options.get("shade")
            value       = options.get("value")
            stat_scale  = options.get("stat_scale")

            if not start_wcid:
                return {"success": False, "error": "Starting WCID is required.", "sql": ""}

            blocks = []
            next_wcid = start_wcid
            for src_wcid in wcids:
                src = data.get(int(src_wcid))
                if not src:
                    continue
                new_wcid = next_wcid
                next_wcid += 1
                orig_name = (src.get("string", {}).get("Name", {}) or {}).get("value", "Item")
                new_name = f"{name_prefix} {orig_name}".strip() if name_prefix else orig_name
                blocks.append(self._gear_clone_one(src, new_wcid, new_name,
                                                    palette, shade, value, stat_scale))

            if not blocks:
                return {"success": False, "error": "No matching source items found.", "sql": ""}

            return {"success": True, "sql": "\n".join(blocks), "error": None,
                    "count": len(blocks), "next_wcid": next_wcid}
        except Exception as e:
            import traceback
            return {"success": False, "error": str(e), "sql": "",
                    "traceback": traceback.format_exc()}

    def _gear_clone_one(self, source: dict, new_wcid: int, new_name: str,
                         palette, shade, value, stat_scale) -> str:
        def deep_copy_props(props):
            return {k: dict(v) for k, v in props.items()}

        int_props = deep_copy_props(source.get("int", {}))
        if palette not in (None, ""):
            if "PaletteTemplate" in int_props:
                int_props["PaletteTemplate"]["value"] = str(palette)
            else:
                int_props["PaletteTemplate"] = {"type": 3, "value": str(palette)}
        if value not in (None, "") and "Value" in int_props:
            int_props["Value"]["value"] = str(value)
        if stat_scale not in (None, ""):
            if "ArmorLevel" in int_props:
                int_props["ArmorLevel"]["value"] = str(stat_scale)
            elif "Damage" in int_props:
                int_props["Damage"]["value"] = str(stat_scale)

        float_props = deep_copy_props(source.get("float", {}))
        if shade not in (None, ""):
            if "Shade" in float_props:
                float_props["Shade"]["value"] = str(shade)
            else:
                float_props["Shade"] = {"type": 12, "value": str(shade)}

        bool_props = deep_copy_props(source.get("bool", {}))
        string_props = deep_copy_props(source.get("string", {}))
        name_type = string_props.get("Name", {}).get("type", 1)
        string_props["Name"] = {"type": name_type, "value": new_name}
        did_props = deep_copy_props(source.get("did", {}))  # always verbatim

        class_name = re.sub(r"[^a-zA-Z0-9]", "", new_name.lower())[:30] or f"item{new_wcid}"

        def emit_block(table, props, fmt):
            if not props:
                return ""
            lines = [f"INSERT INTO `weenie_properties_{table}` (`object_Id`, `type`, `value`)"]
            rows = sorted(props.items(), key=lambda kv: kv[1]["type"])
            for i, (pname, p) in enumerate(rows):
                prefix = "VALUES " if i == 0 else "     , "
                trail = ";" if i == len(rows) - 1 else ""
                lines.append(f"{prefix}({new_wcid}, {p['type']}, {fmt(p['value'])}) /* {pname} */{trail}")
            return "\n".join(lines) + "\n"

        lines = [
            f"DELETE FROM `weenie` WHERE `class_Id` = {new_wcid};\n",
            "INSERT INTO `weenie` (`class_Id`, `class_Name`, `type`, `last_Modified`)",
            f"VALUES ({new_wcid}, '{class_name}', {source.get('weenie_type', 1)}, '{__import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S')}');\n",
            emit_block("int", int_props, lambda v: v),
            emit_block("bool", bool_props, lambda v: v),
            emit_block("float", float_props, lambda v: v),
            emit_block("string", string_props, lambda v: "'" + v.replace("'", "''") + "'"),
            emit_block("d_i_d", did_props, lambda v: v),
        ]
        spells = []  # always start empty — user builds their own spellbook from scratch
        if spells:
            spell_lines = ["INSERT INTO `weenie_properties_spell_book` (`object_Id`, `spell`, `probability`)"]
            for i, sp in enumerate(spells):
                prefix = "VALUES " if i == 0 else "     , "
                trail = ";" if i == len(spells) - 1 else ""
                spell_lines.append(f"{prefix}({new_wcid}, {sp['spell_id']}, {sp['probability']}){trail}")
            lines.append("\n".join(spell_lines))

        return "\n".join(l for l in lines if l)
