# ACEForge PyInstaller build spec — one-file mode
import os, sys
from pathlib import Path

block_cipher = None

# ── Reference files ───────────────────────────────────────────────────────────
refs_dir = Path('aceforge/references')
ref_datas = []
if refs_dir.exists():
    for f in refs_dir.iterdir():
        if f.is_file():
            ref_datas.append((str(f), 'aceforge/references'))

skill_md = Path('aceforge/SKILL.md')
if skill_md.exists():
    ref_datas.append((str(skill_md), 'aceforge'))

# ── Web UI — index.html must land at aceforge/web/index.html in the bundle ───
# Walks subdirectories too (e.g. aceforge/web/gear_data/) so nothing nested
# under web/ is silently dropped from the packaged build — PyInstaller needs
# each file's destination directory specified to preserve the structure.
web_dir = Path('aceforge/web')
web_datas = []
if web_dir.exists():
    for f in web_dir.rglob('*'):
        if f.is_file():
            rel_parent = f.parent.relative_to(web_dir)
            dest_dir = str(Path('aceforge/web') / rel_parent) if str(rel_parent) != '.' else 'aceforge/web'
            web_datas.append((str(f), dest_dir))

# ── ModForge runtime ─────────────────────────────────────────────────────────
# The pre-compiled ACE mod DLLs (one per ACE flavor) and the server-property
# catalog. These are read from disk at emit time, so they must ship with the
# binary — without them ModForge can detect a server but cannot build anything.
modforge_dir = Path('aceforge/modforge')
modforge_datas = []
if modforge_dir.exists():
    for f in modforge_dir.rglob('*'):
        if f.is_file() and f.suffix.lower() in ('.dll', '.json'):
            rel_parent = f.parent.relative_to(modforge_dir)
            dest_dir = (str(Path('aceforge/modforge') / rel_parent)
                        if str(rel_parent) != '.' else 'aceforge/modforge')
            modforge_datas.append((str(f), dest_dir))

# ── App icon ──────────────────────────────────────────────────────────────────
icon_datas = []
icon_file = Path('AF_Icon.ico')
if icon_file.exists():
    icon_datas.append((str(icon_file), '.'))

print(f"[spec] Bundling {len(web_datas)} web file(s): {[d[0] for d in web_datas]}")
print(f"[spec] Bundling {len(ref_datas)} reference file(s)")
print(f"[spec] Bundling {len(modforge_datas)} ModForge runtime file(s)")

a = Analysis(
    ['aceforge/main.py'],
    pathex=['.'],
    binaries=[],
    datas=ref_datas + web_datas + modforge_datas + icon_datas,
    hiddenimports=[
        'webview',
        'webview.platforms.winforms',
        'webview.platforms.edgechromium',
        'clr',
        'pythonnet',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # The LLM SDKs were removed with the AI features; exclude them so a lingering
    # dev-env install can't be auto-bundled and bloat the exe.
    excludes=['customtkinter', 'tkinter', 'PIL',
              'anthropic', 'openai', 'google', 'google.generativeai',
              'httpx', 'httpcore', 'anyio'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='ACEForge',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='AF_Icon.ico' if Path('AF_Icon.ico').exists() else None,
)
