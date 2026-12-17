"""Server detection, config validation and mod emission for ModForge."""

from __future__ import annotations

import json
import re
import shutil
import zipfile
from dataclasses import dataclass, asdict
from pathlib import Path

# The assembly name our runtime DLLs are built with. Used as the default mod name.
#
# The mod folder does NOT have to match this. ACE resolves the entry type from
# ManifestModule.ScopeName -- the module name baked into metadata at compile time --
# not from the file name, so renaming folder + DLL together is safe and the type
# still resolves as "ACEForge.Mod". The only hard rule is folder name == DLL name.
RUNTIME_NAME = "ACEForge"

# Runtime variants we ship, keyed by the flavor detect_server() reports. Adding
# support for another ACE fork means adding a runtime folder and an entry here --
# no changes to emission or the UI.
VARIANTS = {
    "stock":  {"label": "ACE (stock)", "session": "Session",
               "note": "Standard ACEmulator builds."},
    "realms": {"label": "ACRealms",    "session": "ISession",
               "note": "ACRealms and forks derived from it."},
}

# Windows-reserved names plus our own constraint: the mod name becomes a folder
# name and a DLL name, so it has to survive both.
_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} \
    | {f"lpt{i}" for i in range(1, 10)}

# The six assemblies every ACE server ships; used to sanity-check a chosen folder.
ACE_ASSEMBLIES = (
    "ACE.Adapter.dll",
    "ACE.Common.dll",
    "ACE.Database.dll",
    "ACE.DatLoader.dll",
    "ACE.Entity.dll",
    "ACE.Server.dll",
)

ACCESS_LEVELS = ("Player", "Advocate", "Sentinel", "Envoy", "Developer", "Admin")
ACTION_TYPES = ("Message", "Broadcast")

def _resolve_asset(*parts) -> Path:
    """Find a bundled ModForge asset wherever PyInstaller put it.

    Mirrors AppAPI._gear_resolve_web_path: a single Path(__file__).parent guess
    does not reliably resolve inside a one-file bundle, where data files are
    extracted to sys._MEIPASS rather than sitting beside the module.
    """
    import sys

    candidates = []
    if hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)
        candidates += [
            base.joinpath("aceforge", "modforge", *parts),
            base.joinpath("modforge", *parts),
        ]
    here = Path(__file__).parent
    candidates += [
        here.joinpath(*parts),
        here.parent.joinpath("modforge", *parts),
    ]
    for p in candidates:
        if p.exists():
            return p
    return candidates[0]   # first candidate makes the error message informative


class ModForgeError(Exception):
    """Raised for problems worth showing the user verbatim."""


@dataclass
class ACEFlavor:
    """What a chosen server directory turned out to be."""

    flavor: str          # "stock" | "realms"
    target_framework: str
    label: str
    server_dir: str
    supported: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Server detection
# --------------------------------------------------------------------------- #

def detect_server(server_dir: str | Path) -> ACEFlavor:
    """Identify an ACE server from its binaries.

    Flavor is decided by whether ACE.Server declares ISession (ACRealms-style) or
    only the concrete Session (stock-ACE-style). That is the same signal ACE's
    CommandHandler delegate follows, and it is what actually breaks when a mod is
    built for the wrong flavor -- so it is a far better test than looking at
    filenames or version strings.
    """
    server_dir = Path(server_dir).expanduser()

    if not server_dir.is_dir():
        raise ModForgeError(f"Not a folder: {server_dir}")

    # Accept either the server folder itself or its parent (a common mis-pick).
    if not (server_dir / "ACE.Server.dll").is_file():
        nested = server_dir / "Server"
        if (nested / "ACE.Server.dll").is_file():
            server_dir = nested
        else:
            raise ModForgeError(
                f"No ACE.Server.dll in {server_dir}. Pick the folder containing "
                "ACE.Server.exe."
            )

    missing = [a for a in ACE_ASSEMBLIES if not (server_dir / a).is_file()]
    if missing:
        raise ModForgeError(
            "That folder is missing " + ", ".join(missing) + ". It may not be a "
            "complete ACE server install."
        )

    blob = (server_dir / "ACE.Server.dll").read_bytes()

    flavor = "realms" if b"ISession" in blob else "stock"
    label = "ACRealms" if flavor == "realms" else "stock ACE"

    tfms = sorted(set(re.findall(rb"\.NETCoreApp,Version=v([0-9.]+)", blob)))
    tfm = f"net{tfms[-1].decode()}" if tfms else "unknown"

    have_runtime = _runtime_dll(flavor).is_file()
    detail = "" if have_runtime else (
        f"ACEForge has no {label} runtime bundled in this build."
    )

    return ACEFlavor(
        flavor=flavor,
        target_framework=tfm,
        label=label,
        server_dir=str(server_dir),
        supported=have_runtime,
        detail=detail,
    )


def _runtime_dll(flavor: str) -> Path:
    return _resolve_asset("runtime", flavor, f"{RUNTIME_NAME}.dll")


def list_variants() -> list[dict]:
    """Server types this build can produce mods for."""
    out = []
    for key, meta in VARIANTS.items():
        out.append({
            "flavor": key,
            "label": meta["label"],
            "note": meta["note"],
            "available": _runtime_dll(key).is_file(),
        })
    return out


def validate_mod_name(name: str) -> tuple[str, str | None]:
    """Clean a user-supplied mod name. Returns (cleaned, error_or_None).

    The name becomes both a folder and a DLL file name, so it has to be a legal
    Windows path segment. It does NOT have to match the assembly name.
    """
    name = (name or "").strip()
    if not name:
        return RUNTIME_NAME, None                      # empty falls back to default
    if _INVALID_NAME.search(name):
        return name, 'Mod name cannot contain < > : " / \\ | ? *'
    if name.endswith((".", " ")):
        return name, "Mod name cannot end with a dot or space."
    if name.split(".")[0].lower() in _RESERVED:
        return name, f"'{name}' is a reserved Windows name."
    if len(name) > 64:
        return name, "Mod name is too long (64 characters max)."
    return name, None


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #

_catalog_cache: dict | None = None


def load_catalog() -> dict:
    """ACE's server-property catalog: {kind: {key: {default, desc}}}.

    Extracted from ACE's PropertyManager, so it is the authoritative list of keys
    PropertyManager.Modify* will accept. Anything else is silently rejected by the
    server at runtime, which is exactly what we want to catch before emitting.
    """
    global _catalog_cache
    if _catalog_cache is None:
        path = _resolve_asset("tunables.json")
        try:
            _catalog_cache = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise ModForgeError(f"Could not read tunable catalog: {e}") from e
    return _catalog_cache


_features_cache: list | None = None


def load_features() -> list[dict]:
    """Schemas for the optional mod features (Bank, Login, ...).

    One declaration drives both validation here and the form in the UI, so adding a
    feature is a schema entry plus an IFeature in the runtime mod.
    """
    global _features_cache
    if _features_cache is None:
        try:
            data = json.loads(_resolve_asset("features.json").read_text(encoding="utf-8"))
            _features_cache = data.get("features", [])
        except Exception as e:
            raise ModForgeError(f"Could not read feature schema: {e}") from e
    return _features_cache


def _validate_feature(settings: dict, feature: dict, command_names: set, err, warn) -> None:
    """Validate one feature's section against its schema."""
    key = feature["key"]
    section = settings.get(key)
    if section is None:
        return
    if not isinstance(section, dict):
        err(key, f"{feature['label']} settings must be an object.")
        return
    if not section.get("Enabled"):
        return                       # disabled features are not held to their schema

    for field in feature.get("fields", []):
        _validate_field(section.get(field["key"]), field, f"{key}.{field['key']}",
                        command_names, err, warn, section)


def _validate_field(value, field: dict, where: str, command_names: set, err, warn,
                    section: dict | None = None) -> None:
    ftype = field.get("type", "string")
    label = field.get("label", field["key"])

    if ftype == "objectArray":
        items = value or []
        if not isinstance(items, list):
            err(where, f"{label} must be a list.")
            return
        # A minimum can be waived by another field, e.g. an explicit item list is
        # not required when the bank is set to accept anything.
        waiver = field.get("minItemsUnless")
        waived = bool(section and waiver and section.get(waiver))
        if not waived and len(items) < field.get("minItems", 0):
            err(where, field.get("minItemsError",
                                 f"{label} needs at least {field['minItems']} entry."))
            return

        # Fields marked unique must not repeat across the array.
        seen: dict[str, set] = {}
        for i, item in enumerate(items):
            iw = f"{where}[{i}]"
            if not isinstance(item, dict):
                err(iw, "Each entry must be an object.")
                continue
            for sub in field.get("fields", []):
                sv = item.get(sub["key"])
                _validate_field(sv, sub, f"{iw}.{sub['key']}", command_names, err, warn, section)
                if sub.get("unique") and sv is not None:
                    bucket = seen.setdefault(sub["key"], set())
                    if sv in bucket:
                        err(f"{iw}.{sub['key']}", f"{sub.get('label', sub['key'])} {sv} is listed twice.")
                    else:
                        bucket.add(sv)
        return

    if ftype == "stringList":
        if value is not None and not isinstance(value, list):
            err(where, f"{label} must be a list of words.")
        return

    if ftype == "bool":
        if value is not None and not isinstance(value, bool):
            err(where, f"{label} must be true or false.")
        return

    if ftype in ("int", "float", "wcid"):
        if value is None:
            if field.get("required"):
                err(where, f"{label} is required.")
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            err(where, f"{label} must be a number.")
            return
        if ftype in ("int", "wcid") and isinstance(value, float) and value != int(value):
            err(where, f"{label} must be a whole number.")
            return
        if "min" in field and value < field["min"]:
            err(where, f"{label} must be at least {field['min']}"
                       + (f" ({field['help']})" if field.get("help") else "") + ".")
        if "max" in field and value > field["max"]:
            err(where, f"{label} must be at most {field['max']}.")
        return

    # string / text
    text = "" if value is None else str(value)
    if field.get("required") and not text.strip():
        err(where, f"{label} is required.")
        return
    if not text:
        return
    pattern = field.get("pattern")
    if pattern and not re.fullmatch(pattern, text):
        err(where, f"'{text}' - " + field.get("patternHelp", "invalid value."))
        return
    # A feature command must not collide with a user-defined custom command.
    if field.get("uniqueAgainstCommands") and text.lstrip("/").lower() in command_names:
        err(where, f"'/{text.lstrip('/')}' is already defined as a custom command.")


def _kind_of(key: str) -> str | None:
    for kind, entries in load_catalog().items():
        if key in entries:
            return kind
    return None


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #

def validate_settings(settings: dict) -> list[dict]:
    """Check a settings payload. Returns a list of problems (empty == good).

    Each problem is {level, where, message}; "error" blocks emission, "warning"
    does not. Validating here means a mod is never emitted in a state we already
    know the server will reject.
    """
    problems: list[dict] = []

    def err(where, msg):
        problems.append({"level": "error", "where": where, "message": msg})

    def warn(where, msg):
        problems.append({"level": "warning", "where": where, "message": msg})

    if not isinstance(settings, dict):
        return [{"level": "error", "where": "settings",
                 "message": "Settings must be a JSON object."}]

    # ---- tunables -------------------------------------------------------- #
    tunables = settings.get("Tunables", {})
    if not isinstance(tunables, dict):
        err("Tunables", "Tunables must be an object of key/value pairs.")
        tunables = {}

    for key, value in tunables.items():
        kind = _kind_of(key)
        if kind is None:
            err(f"Tunables.{key}",
                f"'{key}' is not a server property this ACE version knows. "
                "It would be silently ignored.")
            continue

        actual = _json_kind(value)
        if actual is None:
            err(f"Tunables.{key}", f"Unsupported value type for '{key}'.")
        elif kind == "bool" and actual != "bool":
            err(f"Tunables.{key}", f"'{key}' expects true/false.")
        elif kind == "string" and actual != "string":
            err(f"Tunables.{key}", f"'{key}' expects text.")
        elif kind in ("long", "double") and actual != "number":
            err(f"Tunables.{key}", f"'{key}' expects a number.")
        elif kind == "long" and isinstance(value, float) and value != int(value):
            err(f"Tunables.{key}", f"'{key}' expects a whole number.")

    # ---- commands -------------------------------------------------------- #
    commands = settings.get("Commands", [])
    if not isinstance(commands, list):
        err("Commands", "Commands must be a list.")
        commands = []

    seen: set[str] = set()
    for i, cmd in enumerate(commands):
        where = f"Commands[{i}]"
        if not isinstance(cmd, dict):
            err(where, "Each command must be an object.")
            continue

        name = str(cmd.get("Name", "")).strip().lstrip("/")
        if not name:
            err(where, "Command needs a name.")
        elif not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            err(f"{where}.Name",
                f"'{name}' - use letters, numbers, hyphen or underscore only.")
        elif name.lower() in seen:
            err(f"{where}.Name", f"Duplicate command '{name}'.")
        else:
            seen.add(name.lower())

        access = str(cmd.get("Access", "Player"))
        if access not in ACCESS_LEVELS:
            err(f"{where}.Access",
                f"'{access}' is not an access level ({', '.join(ACCESS_LEVELS)}).")

        actions = cmd.get("Actions", [])
        if not isinstance(actions, list):
            err(f"{where}.Actions", "Actions must be a list.")
            continue
        if not actions:
            warn(f"{where}.Actions", f"'/{name}' has no actions and will do nothing.")

        for j, action in enumerate(actions):
            aw = f"{where}.Actions[{j}]"
            if not isinstance(action, dict):
                err(aw, "Each action must be an object.")
                continue
            atype = str(action.get("Type", "Message"))
            if atype not in ACTION_TYPES:
                err(f"{aw}.Type",
                    f"'{atype}' is not a known action ({', '.join(ACTION_TYPES)}).")
            if not str(action.get("Text", "")).strip():
                warn(f"{aw}.Text", "Empty message text.")

    # ---- schema-driven features ------------------------------------------ #
    for feature in load_features():
        _validate_feature(settings, feature, seen, err, warn)

    return problems


def _json_kind(value) -> str | None:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return None


# --------------------------------------------------------------------------- #
# Emission
# --------------------------------------------------------------------------- #

def emit_mod(settings: dict, out_dir: str | Path, flavor: str,
             *, mod_name: str = "", author: str = "", description: str = "",
             version: str = "1.0", priority: int = 0,
             make_zip: bool = True) -> dict:
    """Write a drop-in mod folder (and zip). Returns a summary dict."""
    problems = validate_settings(settings)
    if any(p["level"] == "error" for p in problems):
        return {"error": "Settings did not validate.", "problems": problems}

    mod_name, name_error = validate_mod_name(mod_name)
    if name_error:
        return {"error": name_error, "problems": problems}

    runtime = _runtime_dll(flavor)
    if not runtime.is_file():
        label = VARIANTS.get(flavor, {}).get("label", flavor)
        return {"error": f"No {label} runtime bundled with this ACEForge build.",
                "problems": problems}

    out_dir = Path(out_dir).expanduser()
    mod_dir = out_dir / mod_name

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        # Replace wholesale: a stale DLL beside a new Settings.json is the kind of
        # half-updated state that produces bug reports nobody can reproduce.
        if mod_dir.exists():
            shutil.rmtree(mod_dir)
        mod_dir.mkdir(parents=True)

        # File name must match the folder name; the assembly's internal
        # module name is unchanged, so the entry type still resolves.
        shutil.copy2(runtime, mod_dir / f"{mod_name}.dll")

        meta = {
            "Name": mod_name,              # forced to the folder name
            "Author": author or "ACEForge",
            "Description": description or "Generated by ACEForge ModForge.",
            "Version": version,
            "Priority": priority,
            "Enabled": True,
            "HotReload": True,
            # ACEForge registers its commands programmatically. Letting ACE also
            # scan for [CommandHandler] attributes is what breaks across flavors.
            "RegisterCommands": False,
        }
        _write_json(mod_dir / "Meta.json", meta)
        _write_json(mod_dir / "Settings.json", settings)

        zip_path = None
        if make_zip:
            zip_path = out_dir / f"{mod_name}.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
                for f in sorted(mod_dir.rglob("*")):
                    if f.is_file():
                        # Nest under the mod folder so unzipping directly into
                        # <ACE>\Mods produces <Mods>\ACEForge\... in one step.
                        z.write(f, f"{mod_name}/{f.relative_to(mod_dir)}")
    except PermissionError as e:
        return {"error": f"Could not write to {out_dir}: {e}", "problems": problems}
    except OSError as e:
        return {"error": f"Could not write mod: {e}", "problems": problems}

    return {
        "ok": True,
        "mod_dir": str(mod_dir),
        "zip": str(zip_path) if zip_path else None,
        "flavor": flavor,
        "mod_name": mod_name,
        "problems": problems,          # warnings survive to be shown
        "tunables": len(settings.get("Tunables", {}) or {}),
        "commands": len(settings.get("Commands", []) or []),
    }


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
