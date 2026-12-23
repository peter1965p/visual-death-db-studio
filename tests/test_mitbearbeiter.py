"""Gemeinsames Arbeiten: zwei Sitzungen auf derselben Tabelle."""
import os

import pytest

from dbstudio import mitbearbeiter, treiber
from tests import conftest
from tests.conftest import schema_von


def _cfg(db, tmp_path):
    if db.art == "sqlite":
        return {"art": "sqlite", "datei": str(tmp_path / "t.db")}, None
    if db.art == "postgresql":
        return {"art": "postgresql", "host": conftest.PG_HOST, "port": 5432, "datenbank": conftest.PG_DB,
                "benutzer": conftest.PG_USER, "sslmode": "require"}, conftest._pg_passwort()
    host, umgebung, port = ((conftest.MY_HOST, "DBSTUDIO_TEST_MY_PASSWORT", int(os.environ.get("DBSTUDIO_TEST_MY_PORT", 3306))) if db.art == "mysql"
                            else (conftest.MS_HOST, "DBSTUDIO_TEST_MS_PASSWORT", 1433))
    return ({"art": db.art, "host": host, "port": port, "datenbank": conftest.TEST_DB, "benutzer": "dbstudio",
             "sslmode": "require" if db.art == "mysql" else ""}, conftest._passwort(umgebung, f"{db.art}:dbstudio@{host}"))


def test_zwei_sitzungen(db, tmp_path):
    if db.art == "duckdb":
        pytest.skip("DuckDB: nur ein schreibendes Programm")
    cfg, pw = _cfg(db, tmp_path)
    a, b = (mitbearbeiter.wache_fuer(db, cfg, pw) for _ in range(2))
    try:
        s = schema_von(db)
        a.schauen(s, "kunden")
        assert a.andere() == []
        b.schauen(s, "kunden")
        assert [p.bearbeitet for p in a.andere()] == [False]
        assert b.belegen()
        assert not a.belegen()
        assert [p.bearbeitet for p in a.andere()] == [True]
        b.freigeben()
        assert a.belegen()
        assert [p.bearbeitet for p in b.andere()] == [True]
        b.schauen(s, "andere_tabelle")          # Tabellen sperren sich nicht gegenseitig
        assert b.belegen()
        assert a.andere() == []
        b.schliessen()
        assert a.andere() == []
    finally:
        a.schliessen()
        b.schliessen()


def test_nichts_still_ueberschreiben(db):
    s = schema_von(db)
    voll = db.voll(s, "kunden")
    db.abfrage(f"CREATE TABLE {voll} (id integer PRIMARY KEY, name varchar(50), ort varchar(50))")
    db.abfrage(f"INSERT INTO {voll} VALUES (1, 'Anna', 'Bonn')")
    db.abfrage(f"INSERT INTO {voll} VALUES (2, 'Bert', NULL)")
    spalten, ph = ["id", "name", "ort"], db.platzhalter
    update = [(f"UPDATE {voll} SET name = {ph} WHERE id = {ph}", ("Neu", 1))]

    def speichern(erwartet, anweisungen):
        return mitbearbeiter.speichern(db, s, "kunden", spalten, [0], erwartet, anweisungen)

    def name():
        return db.abfrage(f"SELECT name FROM {voll} WHERE id = 1").zeilen[0][0]

    # eine andere Spalte wurde geändert: kein Konflikt
    db.abfrage(f"UPDATE {voll} SET ort = 'Köln' WHERE id = 1")
    assert speichern([((1, "Anna", "Bonn"), [1], True)], update) == 1
    assert name() == "Neu"
    # dieselbe Spalte: nichts wird geschrieben
    with pytest.raises(mitbearbeiter.Ueberholt) as e:
        speichern([((1, "Anna", "Bonn"), [1], True)], [(update[0][0], ("Falsch", 1))])
    assert [(k.spalte, k.jetzt) for k in e.value.konflikte] == [("name", "Neu")]
    assert name() == "Neu"
    # NULL bleibt NULL: Löschen geht; schon gelöschte Zeile wird gemeldet
    loeschen = [(f"DELETE FROM {voll} WHERE id = {ph}", (2,))]
    assert speichern([((2, "Bert", None), [0, 1, 2], False)], loeschen) == 1
    with pytest.raises(mitbearbeiter.Ueberholt) as e:
        speichern([((2, "Bert", None), [0, 1, 2], False)], loeschen)
    assert e.value.konflikte[0].spalte == ""
