"""ACEForge ConverterMixin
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


class ConverterMixin:
    def convert_emotes(self, emote_text: str, wcid: int) -> dict:
        """
        Convert WeenieFab compact emote text → ACEmulator SQL.
        Called from JS as: window.pywebview.api.convert_emotes(text, wcid)

        Returns:
            {
              success:      bool,
              sql:          str,       # ready-to-paste SQL
              warnings:     [str],     # non-fatal parser warnings
              emote_count:  int,
              action_count: int,
              error:        str|None,
            }
        """
        try:
            if not emote_text or not emote_text.strip():
                return {
                    "success": False, "sql": "", "warnings": [],
                    "emote_count": 0, "action_count": 0,
                    "error": "Emote text is empty.",
                }
            try:
                wcid = int(wcid)
            except (TypeError, ValueError):
                wcid = 850000

            result = parse_emote_text(emote_text, wcid)
            if result["error"]:
                return {
                    "success": False,
                    "sql":          "",
                    "warnings":     result["warnings"],
                    "emote_count":  0,
                    "action_count": 0,
                    "error":        result["error"],
                }
            return {
                "success":      True,
                "sql":          result["sql"],
                "warnings":     result["warnings"],
                "emote_count":  result["emote_count"],
                "action_count": result["action_count"],
                "blocks":       result.get("blocks", []),
                "error":        None,
            }
        except Exception as e:
            import traceback
            return {
                "success":      False,
                "sql":          "",
                "warnings":     [traceback.format_exc()],
                "emote_count":  0,
                "action_count": 0,
                "error":        str(e),
            }

    def save_converter_output(self, content: str, base_name: str, ext: str) -> dict:
        """Save JSON<->SQL converter output to the configured Output folder."""
        try:
            output_dir = str(self.config.output_dir or "").strip()
            if not output_dir:
                output_dir = str(Path.home() / "Documents" / "ACEForge" / "output")
            Path(output_dir).mkdir(parents=True, exist_ok=True)

            name = (base_name or "converted").strip() or "converted"
            for ch in r'\/:*?"<>|':
                name = name.replace(ch, "")
            name = name.strip() or "converted"
            ext = (ext or "txt").lstrip(".").lower()

            fpath = Path(output_dir) / f"{name}.{ext}"
            fpath.write_text(content, encoding="utf-8")
            return {"success": True, "path": str(fpath), "folder": output_dir}
        except Exception as e:
            return {"error": str(e)}

    def convert_json_to_sql(self, json_text: str, filename: str = "") -> dict:
        """Convert ACE JSON weenie data to ACE-World SQL."""
        try:
            from aceforge.json_to_sql import extract_and_convert
            sql = extract_and_convert(json_text, filename)
            if not sql:
                return {"error": "No SQL generated — check JSON format."}
            return {"sql": sql}
        except Exception as e:
            return {"error": str(e)}

    def convert_sql_to_json(self, sql_text: str) -> dict:
        """Convert ACE-World SQL weenie INSERT statements back to ACE JSON format."""
        import re, json as _json
        try:
            sql = sql_text.strip()

            def _clean_val(v):
                v = v.strip()
                if v.upper() == "NULL": return None
                if v.upper() == "TRUE": return True
                if v.upper() == "FALSE": return False
                if v.startswith("'") and v.endswith("'"): return v[1:-1].replace("''", "'")
                try: return int(v)
                except ValueError: pass
                try: return float(v)
                except ValueError: pass
                return v

            def _split_value_rows(values_block):
                """Split a VALUES (...) , (...) , (...) block into individual
                row strings, respecting quoted strings and skipping over
                /* comments */ so a stray paren inside a comment can't break
                row boundaries."""
                rows, depth, buf, in_str = [], 0, '', False
                i, n = 0, len(values_block)
                while i < n:
                    ch = values_block[i]
                    if in_str:
                        if ch == "'" and i+1 < n and values_block[i+1] == "'":
                            buf += "''"; i += 2; continue
                        buf += ch
                        if ch == "'": in_str = False
                        i += 1; continue
                    if ch == "'":
                        in_str = True; buf += ch; i += 1; continue
                    if ch == '/' and i+1 < n and values_block[i+1] == '*':
                        end = values_block.find('*/', i+2)
                        i = end + 2 if end >= 0 else n
                        continue
                    if ch == '(':
                        depth += 1
                        if depth == 1:
                            buf = ''
                            i += 1; continue
                    if ch == ')':
                        depth -= 1
                        if depth == 0:
                            rows.append(buf)
                            i += 1; continue
                    if depth >= 1: buf += ch
                    i += 1
                return rows

            def _split_row_values(raw):
                """Quote-aware, comment-aware CSV split of one row's values."""
                vals, cur, in_q = [], '', False
                i, n = 0, len(raw)
                while i < n:
                    ch = raw[i]
                    if in_q:
                        if ch == "'" and i+1 < n and raw[i+1] == "'":
                            cur += "''"; i += 2; continue
                        cur += ch
                        if ch == "'": in_q = False
                        i += 1; continue
                    if ch == "'":
                        in_q = True; cur += ch; i += 1; continue
                    if ch == '/' and i+1 < n and raw[i+1] == '*':
                        end = raw.find('*/', i+2)
                        i = end + 2 if end >= 0 else n
                        continue
                    if ch == ',':
                        vals.append(cur.strip()); cur = ''
                        i += 1; continue
                    cur += ch; i += 1
                if cur.strip(): vals.append(cur.strip())
                return vals

            def _parse_insert(sql_block):
                """Parse an INSERT statement into a list of {col: val} dicts —
                one per VALUES row tuple, since ACE-World SQL commonly writes
                many rows per statement (e.g. one INSERT for all of a
                weenie's int properties)."""
                col_m = re.search(r"INSERT INTO `[^`]+`\s*\(([^)]+)\)", sql_block, re.I)
                val_m = re.search(r"VALUES\s*([\s\S]+?);\s*$", sql_block, re.I)
                if not col_m or not val_m: return []
                cols = [c.strip().strip('`') for c in col_m.group(1).split(',')]
                out = []
                for row_raw in _split_value_rows(val_m.group(1)):
                    vals = _split_row_values(row_raw)
                    out.append({cols[i]: _clean_val(vals[i]) for i in range(min(len(cols), len(vals)))})
                return out

            # Parse all INSERT statements
            all_rows = {}
            for m in re.finditer(r"INSERT INTO `([^`]+)`([^;]+);", re.sub(r"--[^\n]*","",sql), re.I|re.S):
                table = m.group(1).lower()
                rows = _parse_insert("INSERT INTO `" + m.group(1) + "`" + m.group(2) + ";")
                if table not in all_rows: all_rows[table] = []
                all_rows[table].extend(rows)

            # Build JSON structure
            weenie_row = (all_rows.get("weenie") or [{}])[0]
            wcid = weenie_row.get("class_Id") or weenie_row.get("class_id") or 0
            name = ""
            desc = ""

            result = {
                "wcid": wcid,
                "weenieType": weenie_row.get("type") or weenie_row.get("weenie_Type") or 0,
                "intStats": {},  "boolStats": {}, "floatStats": {},
                "stringStats": {}, "didStats": {},
                "positions": {}, "attributes": {}, "skills": [], "spells": []
            }

            for row in all_rows.get("weenie_properties_int", []):
                k = str(row.get("type",""))
                v = row.get("value")
                if k and v is not None: result["intStats"][k] = v

            for row in all_rows.get("weenie_properties_bool", []):
                k = str(row.get("type",""))
                v = row.get("value")
                if k and v is not None: result["boolStats"][k] = bool(int(v))

            for row in all_rows.get("weenie_properties_float", []):
                k = str(row.get("type",""))
                v = row.get("value")
                if k and v is not None: result["floatStats"][k] = v

            for row in all_rows.get("weenie_properties_string", []):
                k = str(row.get("type",""))
                v = row.get("value") or ""
                if k: result["stringStats"][k] = v
                if k == "1": name = v
                if k == "15": desc = v

            for row in all_rows.get("weenie_properties_d_i_d", []):
                k = str(row.get("type",""))
                v = row.get("value")
                if k and v is not None:
                    result["didStats"][k] = f"0x{int(v):08x}" if isinstance(v, int) else str(v)

            for row in all_rows.get("weenie_properties_spell_book", []):
                sp = row.get("spell") or row.get("spell_Id")
                if sp: result["spells"].append({"id": sp, "prob": row.get("probability", 1.0)})

            result["name"] = name
            result["description"] = desc
            return {"json": _json.dumps(result, indent=2)}
        except Exception as e:
            import traceback
            return {"error": str(e), "trace": traceback.format_exc()}

    def generate_item_sql(self, params: dict) -> dict:
        """Generate drop-in SQL for a wieldable, sellable, or droppable item."""
        try:
            from aceforge.json_to_sql import (
                _emit_header, _emit_int_props, _emit_bool_props,
                _emit_float_props, _emit_str_props, _emit_did_props, _slug
            )

            def _si(v, default=0):
                try: return int(str(v).strip()) if str(v).strip() else default
                except: return default
            def _sf(v, default=0.0):
                try: return float(str(v).strip()) if str(v).strip() else default
                except: return default

            name      = params.get("name","New Item").strip() or "New Item"
            slug      = _slug(name)
            wcid      = _si(params.get("wcid",""), 810000)
            item_type = _si(params.get("item_type",""), 6)
            icon_raw  = params.get("icon","0x06001036").strip() or "0x06001036"
            icon_int  = int(icon_raw, 16) if icon_raw.startswith("0x") else _si(icon_raw, 0x06001036)
            value     = _si(params.get("value",""), 0)
            encumb    = _si(params.get("encumb",""), 100)
            desc      = params.get("description","").strip()
            long_desc = params.get("long_desc","").strip() or desc
            preset    = params.get("preset","droppable")

            # Core int props
            int_rows = [(1, item_type, "ItemType")]
            bool_rows = []
            float_rows = []
            str_rows  = [(1, name, "Name"), (15, desc or name, "ShortDesc")]
            if long_desc: str_rows.append((16, long_desc, "LongDesc"))
            did_rows  = [
                (1,  0x02000155, "Setup"),
                (3,  0x20000014, "SoundTable"),
                (8,  icon_int,   "Icon"),
                (22, 0x3400002B, "PhysicsEffectTable"),
            ]

            if preset == "wieldable":
                damage   = _si(params.get("damage",""), 20)
                dmg_type = _si(params.get("damage_type",""), 2)
                variance = _sf(params.get("damage_variance",""), 0.25)
                wskill   = _si(params.get("weapon_skill",""), 36)
                wtime    = _si(params.get("weapon_time",""), 50)
                valid_loc= _si(params.get("valid_locations",""), 32768)
                max_stack= _si(params.get("max_stack",""), 1)
                palette_raw = params.get("palette","").strip()
                int_rows += [
                    (9,  damage,    "Damage"),
                    (10, dmg_type,  "DamageType"),
                    (19, value,     "Value"),
                    (5,  encumb,    "EncumbranceVal"),
                    (8,  max_stack, "MaxStackSize"),
                    (26, valid_loc, "ValidLocations"),
                    (74, wskill,    "WeaponSkill"),
                    (80, wtime,     "WeaponTime"),
                ]
                float_rows += [(19, variance, "DamageVariance")]
                bool_rows  += [(93, True, "Inscribable")]
                if palette_raw and palette_raw.startswith("0x"):
                    did_rows.append((4, int(palette_raw, 16), "PaletteBase"))

            elif preset == "sellable":
                burden   = _si(params.get("burden",""), 100)
                buy_mult = _sf(params.get("buy_price",""), 1.0)
                sell_mult= _sf(params.get("sell_price",""), 0.75)
                max_stack= _si(params.get("max_stack",""), 1)
                int_rows += [
                    (5,  burden,    "EncumbranceVal"),
                    (19, value,     "Value"),
                    (8,  max_stack, "MaxStackSize"),
                ]
                float_rows += [
                    (20, buy_mult,  "SellPrice"),
                ]
                bool_rows  += [
                    (11, True, "Inscribable"),
                    (14, True, "Bonded"),
                ]

            else:  # droppable
                burden    = _si(params.get("burden",""), 100)
                max_stack = _si(params.get("max_stack",""), 1)
                stackable = _si(params.get("stackable",""), 0)
                int_rows += [
                    (5,  burden,    "EncumbranceVal"),
                    (8,  max_stack, "MaxStackSize"),
                    (19, value,     "Value"),
                ]
                if stackable:
                    int_rows.append((256, max_stack, "StackSize"))
                bool_rows += [(93, True, "Inscribable")]

            int_rows  += [(93, 1044, "PhysicsState")]

            lines = [
                f"/* ===== FILE: {wcid}_{slug}.sql ===== */", "",
                f"DELETE FROM `weenie` WHERE `class_Id` = {wcid};", "",
                _emit_header(wcid, name, item_type),
                "", _emit_int_props(wcid, [(r[0], r[1], r[2]) for r in int_rows]),
            ]
            if bool_rows:
                lines += ["", _emit_bool_props(wcid, [(r[0], r[1], r[2]) for r in bool_rows])]
            if float_rows:
                lines += ["", _emit_float_props(wcid, [(r[0], r[1], r[2]) for r in float_rows])]
            if str_rows:
                lines += ["", _emit_str_props(wcid, [(r[0], r[1], r[2]) for r in str_rows])]
            if did_rows:
                lines += ["", _emit_did_props(wcid, [(r[0], r[1], r[2]) for r in did_rows])]
            lines.append("")

            return {"sql": "\n".join(lines)}
        except Exception as e:
            import traceback
            return {"error": str(e), "trace": traceback.format_exc()}
