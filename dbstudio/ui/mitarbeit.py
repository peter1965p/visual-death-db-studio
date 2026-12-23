"""Hinweisleiste über dem Datenraster: wer arbeitet sonst noch an der Tabelle, und ist sie gerade gesperrt?"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QLabel

from .. import mitbearbeiter, verbindungen
from . import arbeiter

TAKT_MS = 3000
PAUSE_S = 600          # so lange ohne Eingabe, dann ist die Tabelle wieder frei


class Mitarbeit(QLabel):
    sperre_geaendert = Signal(bool)

    def __init__(self, eltern=None):
        super().__init__(eltern)
        self.setObjectName("pillWarn")
        self.setWordWrap(True)
        self.hide()
        self.wache = self.treiber = self.ziel = None
        self.andere: list = []
        self.gesperrt = self.abgelaufen = False
        self._seit = 0.0
        self._laeuft = False
        self._bau = threading.Lock()
        self.uhr = QTimer(self)
        self.uhr.setInterval(TAKT_MS)
        self.uhr.timeout.connect(self.tick)
        self.uhr.start()

    @staticmethod
    def sperrt() -> bool:
        return verbindungen.einstellungen().get("gleichzeitig", "sperren") == "sperren"

    def _bereit(self) -> bool:
        return bool(self.ziel and self.wache and self.wache.tabelle == self.ziel)

    def oeffnen(self, t, cfg: dict, schema, tabelle):
        if self.treiber is t and self.ziel == (schema, tabelle):
            return
        if self.treiber is not t:
            self.beenden()
        self.treiber, self.ziel = t, (schema, tabelle)
        self.andere, self.abgelaufen = [], False
        self._zeigen()
        ziel = self.ziel

        def lauf():
            with self._bau:
                if self.treiber is not t or self.ziel != ziel:
                    return None
                if self.wache is None:
                    pw = verbindungen.passwort(cfg) or verbindungen.passwort_gleiches_konto(cfg)
                    wache = mitbearbeiter.wache_fuer(t, cfg, pw)
                    if self.treiber is not t:          # inzwischen getrennt
                        wache.schliessen()
                        return None
                    self.wache = wache
                self.wache.schauen(*ziel)
                return self.wache.andere()
        arbeiter.starte(lauf, lambda a: self._da(ziel, a), self._ausfall)

    def tick(self):
        if not self._bereit() or self._laeuft:
            return
        if self.wache.belegt and time.monotonic() - self._seit > PAUSE_S:
            self.wache.freigeben()
            self.abgelaufen = True
        self._laeuft = True
        wache, ziel = self.wache, self.ziel
        arbeiter.starte(wache.andere, lambda a: self._da(ziel, a), self._ausfall)

    def _da(self, ziel, andere):
        self._laeuft = False
        if andere is not None and ziel == self.ziel:
            self.andere = andere
            self._zeigen()

    def _ausfall(self, fehler):
        """Verbindung für die Erkennung weg: beim nächsten Öffnen neu. Die Prüfung beim Speichern bleibt."""
        self._laeuft = False
        self.beenden()
        self.setText(f"Mitbearbeiter-Erkennung nicht verfügbar: {fehler}")
        self.show()

    def namen(self, nur_schreibende=False) -> str:
        return ", ".join(p.name for p in self.andere if p.bearbeitet or not nur_schreibende)

    def _zeigen(self):
        schreibt = any(p.bearbeitet for p in self.andere)
        gesperrt = schreibt and self.sperrt() and not (self.wache and self.wache.belegt)
        if gesperrt:
            text = f"🔒 {self.namen(True)} bearbeitet diese Tabelle gerade – sie ist so lange für dich gesperrt."
        elif schreibt:
            text = f"⚠ {self.namen(True)} bearbeitet diese Tabelle gerade."
        elif self.andere:
            text = f"👥 Auch offen bei: {self.namen()}"
        elif self.abgelaufen:
            text = "Nach 10 Minuten Pause ist die Tabelle wieder für andere frei."
        else:
            text = ""
        self.setText(text)
        self.setVisible(bool(text))
        if gesperrt != self.gesperrt:
            self.gesperrt = gesperrt
            self.sperre_geaendert.emit(gesperrt)

    def aendern_erlaubt(self) -> bool:
        """Vor jeder Änderung: Bearbeitungssperre holen. False nur, wenn gesperrt wird und jemand schneller war."""
        if not self._bereit():
            return True
        try:
            meine = self.wache.belegen()
            if meine:
                self._seit, self.abgelaufen = time.monotonic(), False
                return True
            if not self.sperrt():
                return True
            self.andere = self.wache.andere()
        except Exception as e:
            self._ausfall(str(e))
            return True
        self._zeigen()
        return False

    def ruhe(self):
        """Keine offenen Änderungen mehr: Sperre abgeben."""
        if self.wache and self.wache.belegt:
            try:
                self.wache.freigeben()
            except Exception as e:
                self._ausfall(str(e))

    def beenden(self):
        wache, self.wache, self.treiber, self.ziel = self.wache, None, None, None
        self.andere, self.abgelaufen, self._laeuft = [], False, False
        if wache:
            try:
                wache.schliessen()
            except Exception:
                pass
        self._zeigen()
