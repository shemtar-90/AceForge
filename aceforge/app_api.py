"""
ACEForge App API
Python methods exposed to the JavaScript frontend via pywebview's js_api.
Called from JS as: window.pywebview.api.method_name(args)
"""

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

from .config_api import ConfigMixin
from .gear_api import GearMixin
from .saved_api import SavedMixin
from .quest_api import QuestMixin
from .dat_api import DatMixin
from .doll_api import DollMixin
from .clothingbase_api import ClothingBaseMixin
from .converter_api import ConverterMixin
from .world_bridge_api import WorldBridgeMixin
from .modforge_bridge_api import ModForgeBridgeMixin


class AppAPI(ConfigMixin, GearMixin, SavedMixin, QuestMixin, DatMixin, DollMixin, ClothingBaseMixin, ConverterMixin, WorldBridgeMixin, ModForgeBridgeMixin):
    def __init__(self, config: Config):
        self.config = config
        self.skill_loader = SkillLoader()
        self._window = None
        self._saved_index = []          # cached searchable saved-item index
        self._saved_index_built = False # rebuilt lazily / after saves

    def set_window(self, window):
        self._window = window

    def ping(self) -> dict:
        """Connectivity test — confirms the Python API bridge is live."""
        return {"ok": True}
