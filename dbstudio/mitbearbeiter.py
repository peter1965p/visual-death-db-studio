"""Gemeinsames Arbeiten: erkennen, wer eine Tabelle offen hat oder gerade bearbeitet, und beim Speichern prüfen,
ob sich die Daten inzwischen geändert haben.

Die Erkennung läuft über Sperren der Datenbank selbst (PostgreSQL: Advisory Locks, MySQL/MariaDB: GET_LOCK,
SQL Server: sp_getapplock) auf einer eigenen Verbindung. Es wird keine Tabelle angelegt und kein Zusatzrecht gebraucht;
endet die Verbindung, verschwindet die Sperre von selbst. SQLite legt kleine Merkdateien neben die Datenbankdatei.
DuckDB lässt ohnehin nur ein schreibendes Programm zu.
"""

from __future__ import annotations

import getpass
import hashlib
import os
import platform
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .treiber import DBFehler, Treiber, oeffne

PG_OFFEN, PG_BEARBEITET = 0x56440001, 0x56440002     # erster Schlüssel der Advisory Locks
PLAETZE = 8                                          # so viele Betrachter je Tabelle werden unterschieden (MySQL/MSSQL)


def ich() -> str:
    try:
        wer = getpass.getuser()
    except Exception:
        wer = "?"
    return f"{wer}@{platform.node() or '?'}"


@dataclass(frozen=True)
class Person:
    name: str
    bearbeitet: bool = False


class Wache:
    """Grundgerüst ohne Erkennung (DuckDB, Datenbank im Speicher)."""

    def __init__(self):
        self.tabelle: tuple[str | None, str] | None = None
        self.belegt = False                  # halten wir die Bearbeitungssperre?
        self.sperre = threading.RLock()

    def schauen(self, schema: str | None, tabelle: str) -> None:
        """Diese Tabelle ist jetzt offen; die vorige wird losgelassen."""
        with self.sperre:
            if self.tabelle == (schema, tabelle):
                return
            self.verlassen()
            self._offen_an(schema, tabelle)
            self.tabelle = (schema, tabelle)

    def verlassen(self) -> None:
        with self.sperre:
            self.freigeben()
            if self.tabelle:
                self._offen_aus()
                self.tabelle = None

    def belegen(self) -> bool:
        """Bearbeitungssperre holen. False: jemand anders hat sie."""
        with self.sperre:
            if not self.belegt and self.tabelle:
                self.belegt = self._belegen()
            return self.belegt or not self.tabelle

    def freigeben(self) -> None:
        with self.sperre:
            if self.belegt:
                self.belegt = False
                self._freigeben()

    def andere(self) -> list[Person]:
        with self.sperre:
            return self._andere() if self.tabelle else []

    def schliessen(self) -> None:
        with self.sperre:
            try:
                self.verlassen()
            finally:
                self._ende()

    # von den Unterklassen gefüllt
    def _offen_an(self, schema, tabelle): pass
    def _offen_aus(self): pass
    def _belegen(self) -> bool: return True
    def _freigeben(self): pass
    def _andere(self) -> list[Person]: return []
    def _ende(self): pass


class _ServerWache(Wache):
    def __init__(self, t: Treiber):
        super().__init__()
        self.t = t

    def _eins(self, sql, werte=None):
        return self.t.abfrage(sql, werte).zeilen[0][0]

    def _ende(self):
        self.t.schliessen()


class PostgreSQLWache(_ServerWache):
    def __init__(self, t):
        super().__init__(t)
        t.abfrage("SELECT set_config('application_name', %s, false)", (f"VDDB {ich()}"[:63],))

    def _offen_an(self, schema, tabelle):
        self.schluessel = f"{schema}.{tabelle}"
        self.t.abfrage("SELECT pg_advisory_lock_shared(%s, hashtext(%s))", (PG_OFFEN, self.schluessel))

    def _offen_aus(self):
        self.t.abfrage("SELECT pg_advisory_unlock_shared(%s, hashtext(%s))", (PG_OFFEN, self.schluessel))

    def _belegen(self):
        return bool(self._eins("SELECT pg_try_advisory_lock(%s, hashtext(%s))", (PG_BEARBEITET, self.schluessel)))

    def _freigeben(self):
        self.t.abfrage("SELECT pg_advisory_unlock(%s, hashtext(%s))", (PG_BEARBEITET, self.schluessel))

    def _andere(self):
        zeilen = self.t.abfrage(
            "SELECT coalesce(a.usename, '?'), coalesce(a.application_name, ''), bool_or(l.classid::bigint = %s) "
            "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
            "WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 2 AND l.pid <> pg_backend_pid() "
            "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
            "AND l.classid::bigint IN (%s, %s) AND l.objid::bigint = (hashtext(%s)::bigint & 4294967295) "
            "GROUP BY l.pid, a.usename, a.application_name",
            (PG_BEARBEITET, PG_OFFEN, PG_BEARBEITET, self.schluessel)).zeilen
        return [Person(f"{u} ({app[5:]})" if app.startswith("VDDB ") else u, bool(b)) for u, app, b in zeilen]


class _NamensWache(_ServerWache):
    """MySQL und SQL Server kennen nur exklusive, benannte Sperren: je Betrachter ein Platz."""

    platz: str | None = None

    def _name(self, art) -> str:
        return f"vd:{art}:{self.hash}"

    def _offen_an(self, schema, tabelle):
        self.hash = hashlib.sha1(f"{self.datenbank}.{schema}.{tabelle}".encode()).hexdigest()[:32]
        self.platz = next((n for n in (self._name(i) for i in range(PLAETZE)) if self._nimm(n)), None)

    def _offen_aus(self):
        if self.platz:
            self._gib(self.platz)
            self.platz = None

    def _belegen(self):
        return self._nimm(self._name("e"))

    def _freigeben(self):
        self._gib(self._name("e"))

    def _andere(self):
        personen = []
        schreibt = None
        if not self.belegt:
            schreibt = self._halter(self._name("e"))
        for i in range(PLAETZE):
            name = self._name(i)
            if name != self.platz and (halter := self._halter(name)) is not None:
                personen.append((halter, self._wer(halter)))
        ergebnis = [Person(wer, halter == schreibt) for halter, wer in personen]
        if schreibt is not None and not any(p.bearbeitet for p in ergebnis):
            ergebnis.append(Person(self._wer(schreibt), True))
        return ergebnis


class MySQLWache(_NamensWache):
    def __init__(self, t):
        super().__init__(t)
        self.datenbank = self._eins("SELECT coalesce(database(), '')")

    def _nimm(self, name):
        return self._eins("SELECT GET_LOCK(%s, 0)", (name,)) == 1

    def _gib(self, name):
        self.t.abfrage("SELECT RELEASE_LOCK(%s)", (name,))

    def _halter(self, name):
        return self._eins("SELECT IS_USED_LOCK(%s)", (name,))

    def _wer(self, halter):
        # fremde Konten sieht nur, wer das PROCESS-Recht hat
        z = self.t.abfrage("SELECT user, host FROM information_schema.processlist WHERE id = %s", (halter,)).zeilen
        return f"{z[0][0]} ({str(z[0][1]).split(':')[0]})" if z else "Jemand"


class SQLServerWache(_NamensWache):
    def __init__(self, t):
        super().__init__(t)
        self.datenbank = self._eins("SELECT db_name()")

    def _nimm(self, name):
        if self._halter(name) is not None:
            return False
        return self._eins("DECLARE @r int; EXEC @r = sp_getapplock @Resource = %s, @LockMode = 'Exclusive', "
                          "@LockOwner = 'Session', @LockTimeout = 0; SELECT @r", (name,)) >= 0

    def _gib(self, name):
        self.t.abfrage("EXEC sp_releaseapplock @Resource = %s, @LockOwner = 'Session'", (name,))

    def _halter(self, name):
        frei = self._eins("SELECT APPLOCK_TEST('public', %s, 'Exclusive', 'Session')", (name,))
        mein = name == self.platz or (self.belegt and name == self._name("e"))
        return None if frei == 1 or mein else name

    def _wer(self, halter):
        return "Jemand"       # den Namen verrät SQL Server nur mit VIEW SERVER STATE


class DateiWache(Wache):
    """SQLite: Merkdateien in „<datei>.vdwache“. Ohne Lebenszeichen verfallen sie nach kurzer Zeit."""

    VERFALL = 20.0

    def __init__(self, datei: str):
        super().__init__()
        self.ordner = Path(datei + ".vdwache")
        self.marke = os.urandom(6).hex()

    def _pfade(self):
        return self.ordner / f"{self.hash}.{self.marke}.offen", self.ordner / f"{self.hash}.bearbeitet"

    def _frisch(self, p: Path) -> bool:
        try:
            if time.time() - p.stat().st_mtime < self.VERFALL:
                return True
            p.unlink()
        except OSError:
            pass
        return False

    def _offen_an(self, schema, tabelle):
        self.hash = hashlib.sha1(f"{schema}.{tabelle}".encode()).hexdigest()[:16]
        self.ordner.mkdir(exist_ok=True)
        self._pfade()[0].write_text(f"{self.marke}\n{ich()}", encoding="utf-8")

    def _offen_aus(self):
        self._pfade()[0].unlink(missing_ok=True)
        try:
            self.ordner.rmdir()       # nur wenn leer
        except OSError:
            pass

    def _belegen(self):
        p = self._pfade()[1]
        self._frisch(p)               # verwaiste Sperre wegräumen
        try:
            with p.open("x", encoding="utf-8") as f:
                f.write(f"{self.marke}\n{ich()}")
            return True
        except FileExistsError:
            return False

    def _freigeben(self):
        self._pfade()[1].unlink(missing_ok=True)

    def _andere(self):
        offen, edit = self._pfade()
        self.ordner.mkdir(exist_ok=True)
        offen.write_text(f"{self.marke}\n{ich()}", encoding="utf-8")      # Lebenszeichen
        if self.belegt:
            edit.touch()
        personen: dict[str, Person] = {}
        for p in [*self.ordner.glob(f"{self.hash}.*.offen"), edit]:
            if not self._frisch(p):
                continue
            try:
                marke, wer = p.read_text(encoding="utf-8").split("\n", 1)
            except (OSError, ValueError):
                continue
            if marke != self.marke:
                personen[marke] = Person(wer, p == edit or (marke in personen and personen[marke].bearbeitet))
        return list(personen.values())


def wache_fuer(t: Treiber, cfg: dict, passwort: str | None) -> Wache:
    """Eigene Verbindung nur für die Sperren, damit Abfragen und Transaktionen sie nicht berühren."""
    klasse = {"postgresql": PostgreSQLWache, "mysql": MySQLWache, "mssql": SQLServerWache}.get(t.art)
    if klasse:
        return klasse(oeffne({k: v for k, v in cfg.items() if not k.startswith("_")}, passwort))
    datei = cfg.get("datei") or ""
    return DateiWache(datei) if t.art == "sqlite" and datei not in ("", ":memory:") else Wache()


# --- Prüfung beim Speichern -------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Konflikt:
    schluessel: tuple              # Werte des Primärschlüssels
    spalte: str = ""               # leer: Zeile wurde gelöscht
    vorher: object = None
    jetzt: object = None


class Ueberholt(DBFehler):
    def __init__(self, konflikte: list[Konflikt]):
        super().__init__("Die Daten wurden inzwischen geändert.")
        self.konflikte = konflikte


def _gleich(a, b) -> bool:
    return a == b or (a != a and b != b)          # NaN


def konflikte(t: Treiber, schema, tabelle, spalten: list[str], pk: list[int], erwartet) -> list[Konflikt]:
    """erwartet: [(ursprüngliche Zeile, zu vergleichende Spaltennummern, wird_geändert)]. Läuft in der Transaktion."""
    wo = " AND ".join(f"{t.zitiere(spalten[i])} = {t.platzhalter}" for i in pk)
    gefunden = []
    for alt, nummern, aendern in erwartet:
        sql = f"SELECT {', '.join(t.zitiere(spalten[i]) for i in nummern)} FROM {t.voll(schema, tabelle)}"
        if aendern and t.art == "mssql":
            sql += " WITH (UPDLOCK, ROWLOCK)"
        sql += f" WHERE {wo}"
        if aendern and t.art in ("postgresql", "mysql"):
            sql += " FOR UPDATE"                  # bis zum COMMIT darf niemand dazwischen
        schluessel = tuple(alt[i] for i in pk)
        zeilen = t.abfrage(sql, schluessel).zeilen
        if not zeilen:
            gefunden.append(Konflikt(schluessel))
            continue
        gefunden += [Konflikt(schluessel, spalten[i], alt[i], neu)
                     for i, neu in zip(nummern, zeilen[0]) if not _gleich(alt[i], neu)]
    return gefunden


def speichern(t: Treiber, schema, tabelle, spalten, pk, erwartet, anweisungen) -> int:
    """Prüfen und schreiben in einer Transaktion; bei Konflikt wird nichts geändert."""
    t.beginnen()
    try:
        k = konflikte(t, schema, tabelle, spalten, pk, erwartet)
        if k:
            raise Ueberholt(k)
        for sql, werte in anweisungen:
            t.abfrage(sql, werte)
        t.bestaetigen()
    except Exception:
        t.zuruecknehmen()
        raise
    return len(anweisungen)
