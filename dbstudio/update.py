"""Selbst-Update auf das neueste GitHub-Release.

Je nach Installationsart: Git-Ordner (Tag holen, nur vorwärts), AppImage (Datei ersetzen), Linux-Archiv
(Programmordner ersetzen, alter bleibt als *.alt), Windows-Installation (Setup starten). Die portable
Windows-Fassung kann sich nicht selbst ersetzen und öffnet nur die Release-Seite.

Die Prüfsumme stammt aus demselben Release: Sie schützt vor kaputten Downloads, nicht vor einem übernommenen Konto.
"""
import hashlib
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__

REPO = "peter1965p/visual-death-db-studio"
NEUESTES = f"https://api.github.com/repos/{REPO}/releases/latest"
SEITE = f"https://github.com/{REPO}/releases/latest"
APPIMAGE = "VisualDeathDBStudio-Linux-x86_64.AppImage"
ARCHIV = "VisualDeathDBStudio-Linux-x86_64.tar.gz"
SETUP = "VisualDeathDBStudio-Windows-Setup.exe"
ORT = Path(__file__).resolve().parent.parent


def nummer(text: str) -> tuple:
    return tuple(int(t) for t in "".join(c if c.isdigit() else " " for c in text).split())


MANIFEST = "https://vd-downloads.paeffgen.workers.dev/versionen.json"      # Versionsliste, die jedes Release mitschreibt


class _KeineWeiterleitung(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def tag_per_weiterleitung(repo: str = REPO, frist: int = 15) -> str:
    """Neueste Version über github.com/<repo>/releases/latest (Weiterleitung auf …/tag/vX). Anders als die API
    (60 Anfragen pro Stunde und Netzadresse) ist das praktisch nicht begrenzt. „“ = unbekannt."""
    anfrage = urllib.request.Request(f"https://github.com/{repo}/releases/latest", method="HEAD", headers={"User-Agent": "VisualDeath"})
    try:
        urllib.request.build_opener(_KeineWeiterleitung).open(anfrage, timeout=frist)
    except urllib.error.HTTPError as e:
        ziel = e.headers.get("Location", "") if e.code in (301, 302, 303, 307, 308) else ""
        return ziel.rsplit("/tag/", 1)[1] if "/tag/" in ziel else ""
    except OSError:
        return ""
    return ""


def release_angaben(holen, tag: str = "") -> dict:
    """API-förmige Angaben (tag_name, body, assets) zum neuesten Release. Erst die Versionsliste, die API nur im Notfall."""
    try:
        eintrag = json.loads(holen(MANIFEST)).get(REPO)
        if isinstance(eintrag, dict) and (not tag or eintrag.get("tag_name", "").lstrip("v") == tag.lstrip("v")):
            return eintrag
    except (OSError, ValueError, AttributeError):
        pass
    return json.loads(holen(NEUESTES))


def art(umgebung=os.environ, gepackt: bool | None = None, plattform: str = sys.platform,
        programm: str = sys.executable, ort: Path = ORT) -> str:
    """git | appimage | archiv | setup | seite"""
    gepackt = getattr(sys, "frozen", False) if gepackt is None else gepackt
    if not gepackt:
        return "git" if (ort / ".git").exists() else "seite"
    if plattform == "win32":
        return "setup" if (Path(programm).parent / "unins000.exe").exists() else "seite"
    if umgebung.get("APPIMAGE"):
        return "appimage"
    return "archiv" if Path(programm).parent.name == "VisualDeathDBStudio" else "seite"


def laden(url: str) -> bytes:
    try:
        import certifi  # im Paket fehlt sonst auf manchen Distributionen der Zertifikatspfad
        kontext = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        kontext = ssl.create_default_context()
    anfrage = urllib.request.Request(url, headers={"User-Agent": "VisualDeathDBStudio"})
    with urllib.request.urlopen(anfrage, timeout=120, context=kontext) as r:
        return r.read()


def pruefen(holen=laden, version: str = __version__, tag_holen=None) -> dict | None:
    """Angaben zur neueren Version oder None. Wirft bei Netzfehlern. Normalfall ohne GitHub-API: Weiterleitung, dann Versionsliste."""
    if tag_holen is None:      # mit eigenem `holen` (Tests) gibt es keine Weiterleitungsabfrage
        tag_holen = tag_per_weiterleitung if holen is laden else (lambda: "")
    tag = tag_holen()
    if tag and nummer(tag) <= nummer(version):
        return None            # aktuell – ohne einen Aufruf der API
    d = release_angaben(holen, tag)
    tag = d.get("tag_name", "")
    if nummer(tag) <= nummer(version):
        return None
    return {"version": tag, "notizen": d.get("body") or "",
            "dateien": {a["name"]: a["browser_download_url"] for a in d.get("assets", [])}}


def geprueft(angaben: dict, name: str, summen_name: str, holen=laden) -> bytes:
    dateien = angaben["dateien"]
    if name not in dateien or summen_name not in dateien:
        raise RuntimeError("Dem Release fehlt das Paket (wird es noch gebaut?) – nichts verändert.")
    summen = holen(dateien[summen_name]).decode()
    inhalt = holen(dateien[name])
    erwartet = next((z.split()[0] for z in summen.splitlines() if z.split()[1:] and z.split()[1].lstrip("*") == name), "")
    if hashlib.sha256(inhalt).hexdigest() != erwartet:
        raise RuntimeError("Die Prüfsumme passt nicht – nichts verändert.")
    return inhalt


def _git(ort: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(ort), *args], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"git {args[0]} fehlgeschlagen: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def git_einspielen(tag: str, ort: Path = ORT) -> None:
    if not (tag.startswith("v") and tag[1:].replace(".", "").isdigit()):
        raise RuntimeError("Unerwarteter Versionsname – nichts verändert.")
    if _git(ort, "status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError("Im Ordner liegen eigene Änderungen – nichts verändert.")
    _git(ort, "fetch", "--quiet", "origin", f"refs/tags/{tag}:refs/tags/{tag}")
    _git(ort, "merge", "--quiet", "--ff-only", f"refs/tags/{tag}")


def appimage_ersetzen(inhalt: bytes, ziel: Path) -> None:
    neu = ziel.with_name(ziel.name + ".neu")
    neu.write_bytes(inhalt)
    neu.chmod(0o755)
    os.replace(neu, ziel)


def archiv_ersetzen(inhalt: bytes, ordner: Path) -> None:
    with tempfile.TemporaryDirectory(dir=ordner.parent) as tmp:
        with tarfile.open(fileobj=io.BytesIO(inhalt), mode="r:gz") as t:
            t.extractall(tmp, filter="data")
        neu = Path(tmp) / "VisualDeathDBStudio"
        if not (neu / "VisualDeathDBStudio").is_file():
            raise RuntimeError("Das Paket ist unvollständig – nichts verändert.")
        alt = ordner.with_name(ordner.name + ".alt")
        shutil.rmtree(alt, ignore_errors=True)
        ordner.rename(alt)
        try:
            neu.rename(ordner)
        except OSError:
            alt.rename(ordner)
            raise


def aktualisieren(angaben: dict, wie: str) -> list | None:
    """Spielt ein und gibt den Befehl für den Neustart zurück (None: nur beenden)."""
    if wie == "git":
        git_einspielen(angaben["version"])
        return [sys.executable, "-m", "dbstudio"]
    if wie == "appimage":
        ziel = Path(os.environ["APPIMAGE"])
        appimage_ersetzen(geprueft(angaben, APPIMAGE, "SHA256SUMS-Linux.txt"), ziel)
        return [str(ziel)]
    if wie == "archiv":
        archiv_ersetzen(geprueft(angaben, ARCHIV, "SHA256SUMS-Linux.txt"), Path(sys.executable).parent)
        return [sys.executable]
    if wie == "setup":
        datei = Path(tempfile.mkdtemp()) / SETUP
        datei.write_bytes(geprueft(angaben, SETUP, "SHA256SUMS-Windows.txt"))
        subprocess.Popen([str(datei)])  # der Installer fragt selbst und startet danach auf Wunsch neu
        return None
    raise RuntimeError("Diese Fassung kann sich nicht selbst ersetzen.")


def neu_starten(befehl: list) -> None:
    os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    os.environ["PYTHONPATH"] = str(ORT)
    os.execv(befehl[0], befehl)
