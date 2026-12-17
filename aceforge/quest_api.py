"""ACEForge QuestMixin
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


class QuestMixin:
    def get_quest_templates(self) -> list:
        """Return list of available quest templates for the UI."""
        return get_all_templates()

    def get_quest_template_fields(self, template_id: str) -> list:
        """Return field definitions for a specific template."""
        return get_template_fields(template_id)

    def generate_quest_template(self, template_id: str, params_json: str) -> dict:
        """
        Deterministically generate all SQL files for a quest template.
        Everything — WCIDs, quest flags, generator rows, structure, and NPC
        dialogue — comes straight from the template; no AI post-processing.
        Returns {success, files: [{filename, sql, type}], error}
        """
        try:
            params = json.loads(params_json)
        except Exception as e:
            return {"success": False, "error": f"Invalid params: {e}", "files": []}

        try:
            files = run_template(template_id, params, self.config)
            # Process emote scripts in each file (WeenieFab blocks → SQL)
            for f in files:
                f["sql"] = self._process_emote_scripts(f["sql"])
            return {"success": True, "files": files, "error": None}
        except Exception as e:
            import traceback
            return {"success": False, "error": str(e), "files": [],
                    "traceback": traceback.format_exc()}

    def save_quest_file(self, filename: str, sql: str) -> dict:
        """Save a single quest template output file."""
        return self._save_single_file(sql, filename)

    def _process_emote_scripts(self, text: str) -> str:
        """
        Scan AI output for WeenieFab emote blocks and convert them to SQL.

        Marker format (written by AI):
            -- EMOTE SCRIPT (WCID: 850000)
            Use:
                - Tell: Hello!
            -- END EMOTE SCRIPT

        Each block is replaced with the converted SQL in-place.
        Conversion errors are left as SQL comments so the file is still usable.
        """
        import re
        pattern = re.compile(
            r'--\s*EMOTE SCRIPT\s*\(WCID:\s*(\d+)\)\s*\n(.*?)\n\s*--\s*END EMOTE SCRIPT',
            re.DOTALL | re.IGNORECASE,
        )

        def _replace(m: re.Match) -> str:
            wcid   = int(m.group(1))
            script = m.group(2).strip()
            if not script:
                return ''
            try:
                result = parse_emote_text(script, wcid)
                if result['error']:
                    return (
                        f'-- EMOTE CONVERSION ERROR: {result["error"]}\n'
                        f'-- Original script preserved below:\n'
                        + m.group(0)
                    )
                # Prefix with summary comment
                header = (
                    f'-- Emote rows: {result["emote_count"]}  '
                    f'Action rows: {result["action_count"]}\n'
                )
                warnings = ''.join(
                    f'-- WARN: {w}\n' for w in result['warnings']
                )
                return header + warnings + result['sql']
            except Exception as exc:
                return (
                    f'-- EMOTE CONVERSION EXCEPTION: {exc}\n'
                    + m.group(0)
                )

        converted = pattern.sub(_replace, text)
        n_blocks   = len(pattern.findall(text))
        if n_blocks:
            print(f'[EMOTE] converted {n_blocks} emote block(s)', flush=True)
        return converted

    # ── DAT Loader — 3D model preview ────────────────────────────────────────

    # The AC client DAT set. portal is the only one the 3D preview needs today;
    # the rest (cell=landblocks/terrain, highres=hi-res textures, local=UI
    # strings) are discovered too so future features can use them without any
    # extra wiring. Maps the client filename → the config key its path is cached
    # under.
