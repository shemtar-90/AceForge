"""ModForge — build ready-to-drop ACE Harmony mods from configuration.

ACEForge ships one pre-compiled runtime mod per ACE flavor. Creating a mod is
therefore a file copy plus JSON generation: there is no compiler involved, so an
emitted mod cannot fail to build on the user's machine.

The deep checks that the DLL satisfies ACE's load contract (entry type resolution,
command handler delegate signatures) run against the .NET metadata at *our* build
time, not here — the DLLs are fixed artifacts. What this package validates per emit
is the part that actually varies: the configuration.
"""

from .packager import (
    ACEFlavor,
    ModForgeError,
    detect_server,
    emit_mod,
    list_variants,
    load_features,
    load_catalog,
    validate_mod_name,
    validate_settings,
)

__all__ = [
    "ACEFlavor",
    "ModForgeError",
    "detect_server",
    "emit_mod",
    "list_variants",
    "load_features",
    "load_catalog",
    "validate_mod_name",
    "validate_settings",
]
