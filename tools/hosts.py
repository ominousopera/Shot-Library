"""Install the Shot Library extension into After Effects and Premiere Pro, for the AE and PR buttons.

  uv run python -m tools.hosts install          install it, or update it to this version of the project
  uv run python -m tools.hosts install --port N  point it at a service on port N instead of the settings' port
  uv run python -m tools.hosts uninstall        remove it and put PlayerDebugMode back if install turned it on

The extension is a CEP panel in each app: hosts/cep (shared) with hosts/ae or hosts/pr is copied into
~/Library/Application Support/Adobe/CEP/extensions/<bundle id>, and PlayerDebugMode is turned on for CSXS 12, the
CEP version of After Effects and Premiere Pro 2025 (25.0) and later: the apps load no unsigned panel without it
(GUIDE.md, The AE and PR buttons). Older versions run an older CEP and get no panel, so install puts a
panel only into an app it finds in /Applications at 2025 or later and names the others; the manifests ask for 25.0
or later too. Then open each panel once: Window > Extensions > Shot Library; the app keeps it in the workspace.
Every copy gets config.js with the service's address: 127.0.0.1 and the port from the settings.
data/hosts.json records what was installed: the service shows the AE and PR buttons by it, and an update of
Shot Library (Settings) updates the extension by it. It also keeps PlayerDebugMode as it was before the first install, until uninstall puts
it back; uninstall leaves the setting on while another unsigned panel is installed, which needs it too.
Restart After Effects and Premiere Pro after an install to load the new version.
The only command this runs is defaults, with a list of arguments.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .common import PROJECT, Stop

IDS = {"ae": "local.shotlibrary.ae", "pr": "local.shotlibrary.pr"}   # the CEP panels' bundle ids
APPS = {"ae": "After Effects", "pr": "Premiere Pro"}
CSXS = "12"                              # the CEP version After Effects and Premiere Pro 25.0 and later load panels by
OLDEST = 2025                            # the first year of the apps the panels load in: version 25.0, CSXS 12
APPS_DIR = Path("/Applications")
# "Adobe After Effects 2025", "Adobe Premiere Pro (Beta)": the folder an app's installer makes in /Applications
APP_FOLDER = re.compile(r"Adobe (After Effects|Premiere Pro)(?: CC)? (\d{4}|\(Beta\))")
MARKER = "hosts.json"                    # server/hosts.py reads it too
WAS = "debug_mode_was"                   # in hosts.json: PlayerDebugMode before the first install, until put back
SKIP = {".DS_Store", "config.js"}        # config.js is written for this Mac's port
DEFAULTS = "/usr/bin/defaults"
DOMAIN = f"com.adobe.CSXS.{CSXS}"
KEY = "PlayerDebugMode"
TYPES = {"string": "-string", "integer": "-int", "float": "-float", "boolean": "-bool"}   # defaults read-type -> flag
SIGNATURE = Path("META-INF") / "signatures.xml"   # a signed panel loads without PlayerDebugMode
SYSTEM_CEP = Path("/Library/Application Support/Adobe/CEP/extensions")   # panels installed for every user


def config_js(port: int) -> str:
    return ("// The Shot Library service this extension connects to: 127.0.0.1 and the port from its settings.\n"
            "// tools/hosts.py writes this file when it installs the extension.\n"
            f'module.exports = {{ url: "http://127.0.0.1:{int(port)}" }};\n')


def cep_root(home: Path) -> Path:
    return home / "Library" / "Application Support" / "Adobe" / "CEP" / "extensions"


def cep_dir(home: Path, key: str) -> Path:
    return cep_root(home) / IDS[key]


def port_of(config: str) -> int | None:
    """The port in an installed panel's config.js; None when the file isn't what config_js() writes."""
    m = re.search(r'url: "http://127\.0\.0\.1:(\d{1,5})"', config)
    return int(m.group(1)) if m else None


def files(src: Path) -> list[Path]:
    """The extension's files, relative, sorted; no dotfiles, no config.js, no links."""
    out = []
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if any(part.startswith(".") for part in rel.parts) or rel.name in SKIP:
            continue
        if p.is_symlink():
            raise Stop(f"{p} is a link: the extension's files must be plain files.")
        if p.is_file():
            out.append(rel)
    return out


def read_marker(data: Path) -> dict:
    try:
        d = json.loads((data / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def write_marker(data: Path, d: dict) -> None:
    p = data / MARKER
    if not d:
        p.unlink(missing_ok=True)
        return
    tmp = p.with_name(f".{MARKER}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def ours(folder: Path, key: str) -> bool:
    """The folder holds our panel: its manifest names our bundle id. Another folder of that name is not removed."""
    try:
        return f'ExtensionBundleId="{IDS[key]}"' in (folder / "CSXS" / "manifest.xml").read_text(encoding="utf-8")
    except OSError:
        return False


def twins(home: Path, key: str) -> list[Path]:
    """Copies of our panel under another bundle id (<anything>.shotlibrary.<key>, named Shot Library in its manifest).
    The app would load both, so install and uninstall remove them."""
    out = []
    for p in sorted(cep_root(home).glob(f"*.shotlibrary.{key}")):
        if p.name == IDS[key] or p.name.startswith(".") or p.is_symlink():
            continue
        try:
            manifest = (p / "CSXS" / "manifest.xml").read_text(encoding="utf-8")
        except OSError:
            continue
        if f'ExtensionBundleId="{p.name}"' in manifest and 'ExtensionBundleName="Shot Library"' in manifest:
            out.append(p)
    return out


# --- PlayerDebugMode ------------------------------------------------------------------------------

def defaults(run, *args: str):
    return run([DEFAULTS, *args], capture_output=True, encoding="utf-8", errors="replace")


def debug_mode(run) -> str | None:
    """PlayerDebugMode for CSXS 12 as defaults reads it; None when it isn't set."""
    r = defaults(run, "read", DOMAIN, KEY)
    return r.stdout.strip() if r.returncode == 0 else None


def debug_type(run) -> str | None:
    """The type defaults keeps PlayerDebugMode in ("string", "integer", ...), so it goes back as it was."""
    r = defaults(run, "read-type", DOMAIN, KEY)
    kind = r.stdout.strip().removeprefix("Type is ") if r.returncode == 0 else ""
    return kind if kind in TYPES else None


def recorded(marker: dict) -> dict | None:
    """PlayerDebugMode before the first install, as hosts.json keeps it."""
    was = marker.get(WAS)
    return was if isinstance(was, dict) else None


def unsigned_panels(roots: list[Path]) -> list[str]:
    """The other unsigned CEP panels in roots: they load only with PlayerDebugMode on."""
    out = []
    for root in roots:
        try:
            kids = sorted(root.iterdir())
        except OSError:
            continue
        for p in kids:
            if (p.name.startswith(".") or p.name in IDS.values() or not p.is_dir()
                    or (p / SIGNATURE).is_file()):
                continue
            out.append(p.name)
    return out


def restore_debug_mode(run, was: dict) -> tuple[bool, str]:
    """Puts PlayerDebugMode back as it was before the first install. Whether that is done, and the line to show.
    A value someone changed since is theirs and stays."""
    if debug_mode(run) != "1":
        return True, ""
    value = was.get("value")
    if value is None:
        args = ["delete", DOMAIN, KEY]
    else:
        flag = TYPES.get(was.get("type") or "")
        args = ["write", DOMAIN, KEY] + ([flag] if flag else []) + [str(value)]
    if defaults(run, *args).returncode == 0:
        return True, "PlayerDebugMode is back as it was."
    return False, f"PlayerDebugMode couldn't be put back: run defaults {' '.join(args)} in Terminal."


# --- the CEP panels -------------------------------------------------------------------------------

def install_cep(project: Path, home: Path, port: int, run, marker: dict, key: str) -> str:
    """hosts/cep and hosts/<key> together as one panel folder, with config.js for this Mac's port."""
    app = APPS[key]
    srcs = [project / "hosts" / "cep", project / "hosts" / key]
    if not (srcs[1] / "CSXS" / "manifest.xml").is_file() or not (srcs[0] / "js" / "main.js").is_file():
        raise Stop(f"{srcs[1]} or {srcs[0]} is incomplete: the project's copy of the extension is damaged.")
    target = cep_dir(home, key)
    if target.exists() and not ours(target, key):
        raise Stop(f"{target} holds another panel, so it was left alone. Move it away, then run the install again.")
    again = target.exists()
    new = target.with_name(f".{IDS[key]}.new")
    shutil.rmtree(new, ignore_errors=True)
    for src in srcs:
        for rel in files(src):
            (new / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src / rel, new / rel)
    (new / "config.js").write_text(config_js(port), encoding="utf-8")
    if target.exists():
        shutil.rmtree(target)
    os.replace(new, target)
    for p in twins(home, key):
        shutil.rmtree(p)

    now = debug_mode(run)
    if now != "1":
        before = {"value": None} if now is None else {"value": now, "type": debug_type(run)}
        r = defaults(run, "write", DOMAIN, KEY, "1")
        if r.returncode != 0 or debug_mode(run) != "1":
            raise Stop(f"{app}: the panel is copied, but PlayerDebugMode couldn't be turned on, so {app} won't load "
                       f"it. Run in Terminal: defaults write {DOMAIN} {KEY} 1")
        # Kept across reinstalls: uninstall puts back what was there before the first install.
        if recorded(marker) is None:
            marker[WAS] = before
    entry = dict(marker.get(key) or {})
    entry.pop("seen", None)
    entry["installed"] = True
    marker[key] = entry
    if again:
        return f"{app}: panel updated. Restart {app} to load it."
    return (f"{app}: panel installed. Restart {app}, then open Window > Extensions > Shot Library once; {app} keeps "
            "it in the workspace.")


def uninstall_cep(home: Path, key: str) -> str:
    target = cep_dir(home, key)
    if target.exists():
        if not ours(target, key):
            raise Stop(f"{target} holds another panel, so it was left alone.")
        shutil.rmtree(target)
    for p in twins(home, key):
        shutil.rmtree(p)
    return f"{APPS[key]}: panel removed."


def app_versions(apps: Path) -> dict[str, list[str]]:
    """After Effects and Premiere Pro in apps by their folders' names: the years, "(Beta)" for a beta."""
    try:
        names = sorted(p.name for p in apps.iterdir())
    except OSError:
        return {}
    key = {name: k for k, name in APPS.items()}
    out: dict[str, list[str]] = {}
    for n in names:
        m = APP_FOLDER.fullmatch(n)
        if m:
            out.setdefault(key[m.group(1)], []).append(m.group(2))
    return out


def new_enough(version: str) -> bool:
    return not version.isdigit() or int(version) >= OLDEST


def app_check(key: str, versions: list[str], apps: Path) -> tuple[bool, str]:
    """Whether the app is there at 2025 or later, and a line about its versions that load no panel."""
    app = APPS[key]
    old = [f"{app} {v}" for v in versions if not new_enough(v)]
    if any(new_enough(v) for v in versions):
        return True, (f"{', '.join(old)} won't load the panel: only {app} 2025 (25.0) and newer do." if old else "")
    if old:
        return False, (f"{', '.join(old)} won't load the panel: it needs {app} 2025 (25.0) or newer, so the panel "
                       "wasn't installed.")
    return False, f"{app}: not found in {apps}, so its panel wasn't installed."


# --- commands ---------------------------------------------------------------------------------

def install(project: Path = PROJECT, out=print, run=subprocess.run, home: Path | None = None,
            settings=None, only: tuple[str, ...] = ("ae", "pr"), port: int | None = None,
            apps: Path | None = None) -> int:
    """Installs or updates the panels of the hosts in only; 0 when all of it went through. port replaces the
    settings' port, for a service on another port. apps is where to look for the apps: a panel goes only into an app found
    there at 2025 or later; without apps, into every host in only."""
    own_port, data = (settings or _settings)()
    port = port or own_port
    home = home or Path.home()
    marker = read_marker(data)
    failed = False
    found = app_versions(apps) if apps is not None else None
    placed = 0
    for key in only:
        if found is not None:
            there, note = app_check(key, found.get(key, []), apps)
            if note:
                out(note)
            if not there:
                continue
        try:
            out(install_cep(project, home, port, run, marker, key))
        except (Stop, OSError) as e:
            failed = True
            out(f"{APPS[key]}: not installed: {e}")
            continue
        placed += 1
    if found is not None and not placed and not failed:
        out(f"Nothing was installed: the AE and PR buttons need {' or '.join(APPS[k] for k in only)} "
            f"{OLDEST} (25.0) or newer.")
        failed = True
    write_marker(data, marker)
    return 1 if failed else 0


def installed(data: Path) -> tuple[str, ...]:
    """The hosts this command installed a panel into (data/hosts.json)."""
    marker = read_marker(data)
    return tuple(k for k in ("ae", "pr") if isinstance(marker.get(k), dict) and marker[k].get("installed"))


def update(project: Path, data: Path, port: int, run, home: Path | None = None) -> tuple[bool, list[str]]:
    """For an update of Shot Library: installs this version wherever it was installed before. Whether all went through,
    and the lines to show."""
    lines: list[str] = []
    code = install(project, out=lines.append, run=run, home=home, settings=lambda: (port, data),
                   only=installed(data))
    return code == 0, lines


def uninstall(project: Path = PROJECT, out=print, run=subprocess.run, home: Path | None = None,
              settings=None, system: Path | None = SYSTEM_CEP) -> int:
    """Removes both panels. PlayerDebugMode goes back to what it was before the first install once both are gone
    and no other unsigned panel is installed (in home's CEP folder or in system, the one for every user)."""
    _, data = (settings or _settings)()
    home = home or Path.home()
    marker = read_marker(data)
    was = recorded(marker)
    failed = False
    for key in ("ae", "pr"):
        try:
            out(uninstall_cep(home, key))
        except (Stop, OSError) as e:
            failed = True
            out(f"{APPS[key]}: not removed: {e}")
            continue
        marker.pop(key, None)
    if not failed and was is not None:
        others = unsigned_panels([cep_root(home)] + ([system] if system is not None else []))
        if others:
            out(f"PlayerDebugMode stays on: other unsigned panels may need it ({', '.join(others[:3])}"
                f"{', …' if len(others) > 3 else ''}). Once they are gone, run this command again to put it back.")
        else:
            done, note = restore_debug_mode(run, was)
            if note:
                out(note)
            if done:
                marker.pop(WAS, None)
    write_marker(data, marker)
    return 1 if failed else 0


def _settings() -> tuple[int, Path]:
    from .launcher import settings_for
    return settings_for("hosts")


def port_number(text: str) -> int:
    """--port N: a port a service can listen on without root."""
    try:
        n = int(text)
    except ValueError:
        n = 0
    if not 1024 <= n <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a port; give a number from 1024 to 65535, like 8791")
    return n


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m tools.hosts", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["install", "uninstall"])
    p.add_argument("--port", type=port_number, metavar="N",
                   help="the port of the service to point the extension at; the settings' port by default")
    args = p.parse_args(argv)
    if sys.platform != "darwin":
        print("The extension installs on macOS only.", file=sys.stderr)
        sys.exit(1)
    try:
        code = install(port=args.port, apps=APPS_DIR) if args.command == "install" else uninstall()
    except Stop as e:
        print(str(e), file=sys.stderr)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
