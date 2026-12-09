"""approve-images: die Nutzungsgrundlage gespeicherter VLB-TIX-Bilder auf "basis: approved" setzen, mit Nachweis.

    python -m bild_service approve-images --reference "<wer hat freigegeben, wann, Ticket/E-Mail>" --dry-run
    python -m bild_service approve-images --reference "<wer hat freigegeben, wann, Ticket/E-Mail>"

Die rights_note eines Bildes hält fest, auf welcher Grundlage es heruntergeladen wurde (der Text aus
vlbtix_permission_reference zum Zeitpunkt des Downloads, z. B. "basis: Testing only ... approval pending"). Ein erneuter
Besuch ändert sie nicht. Liegt die Freigabe auch für früher gespeicherte Bilder vor, setzt dieser Befehl sie auf
"basis: approved" - genau wie bei den Bildern, die nach der Freigabe kamen (Abschnitt bleibt unverändert). Die alte
Notiz, die Freigabereferenz und der Zeitpunkt bleiben je Zeile in der Tabelle image_rights_changes erhalten.
Betroffen sind nur Bilder von VLB-TIX (Notiz beginnt mit "VLB-TIX section"); andere Quellen bleiben, wie sie sind.
"""
from __future__ import annotations

import sqlite3
from collections import Counter

from .config import Settings
from .db import now
from .util import log

APPROVED = "basis: approved"
VLBTIX_PREFIX = "VLB-TIX section"
TABLE = """
CREATE TABLE IF NOT EXISTS image_rights_changes (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL, row_key TEXT NOT NULL, isbn13 TEXT NOT NULL, image_id TEXT,
    old_note TEXT, new_note TEXT NOT NULL, reference TEXT NOT NULL, changed_at TEXT NOT NULL);
"""
_WHERE = ("rights_note LIKE 'VLB-TIX section%' AND lower(rights_note) NOT LIKE '%basis: approved%'")


def approved_note(note: str) -> str:
    """'VLB-TIX section 'Bühne'; basis: Testing only ...' -> 'VLB-TIX section 'Bühne'; basis: approved'."""
    head = note.split("; basis:", 1)[0] if "; basis:" in note else note.rstrip("; ")
    return f"{head}; {APPROVED}"


def _basis(note: str | None) -> str:
    return (note or "").split("basis:", 1)[1].strip() if "basis:" in (note or "") else "(keine Angabe)"


def approve_images(conn: sqlite3.Connection, settings: Settings, reference: str, dry_run: bool = False,
                   isbns: list[str] | None = None) -> dict:
    from .sources.vlbtix_parallel import PENDING_WORDS
    ref = " ".join((reference or "").split())
    if len(ref) < 8:
        raise ValueError('--reference angeben: wer hat freigegeben, wann, Ticket oder E-Mail, z. B. '
                         '"IT/Recht (Name), 09.12.2026, Ticket 4711"')
    if PENDING_WORDS.search(ref):
        raise ValueError(f"die Referenz beschreibt noch einen Test oder eine ausstehende Freigabe: {ref!r}")
    sel, args = _WHERE, []
    if isbns:
        sel += f" AND isbn13 IN ({','.join('?' * len(isbns))})"
        args = list(isbns)
    conn.executescript(TABLE)
    imgs = conn.execute(f"SELECT image_key, isbn13, image_id, rights_note FROM images WHERE {sel}", args).fetchall()
    srcs = conn.execute(f"SELECT source_id, isbn13, image_id, rights_note FROM image_sources WHERE {sel}",
                        args).fetchall()
    before = Counter(_basis(r[3]) for r in imgs)
    res = {"dry_run": dry_run, "reference": ref, "images": len(imgs), "image_sources": len(srcs),
           "books": len({r[1] for r in imgs} | {r[1] for r in srcs}), "old_basis": dict(before)}
    if not dry_run and (imgs or srcs):
        ts = now()
        with conn:
            for table, key_col, rows in (("images", "image_key", imgs), ("image_sources", "source_id", srcs)):
                for key, isbn, image_id, note in rows:
                    new = approved_note(note)
                    conn.execute(f"UPDATE {table} SET rights_note=? WHERE {key_col}=?", (new, key))
                    conn.execute("INSERT INTO image_rights_changes(table_name, row_key, isbn13, image_id, old_note, "
                                 "new_note, reference, changed_at) VALUES (?,?,?,?,?,?,?,?)",
                                 (table, str(key), isbn, image_id, note, new, ref, ts))
        log.info("approve-images: %d Bilder (%d Quellenzeilen) auf '%s' gesetzt", len(imgs), len(srcs), APPROVED)
    left = conn.execute(f"SELECT COUNT(*) FROM images WHERE {_WHERE}").fetchone()[0]
    total = conn.execute(f"SELECT COUNT(*) FROM images WHERE rights_note LIKE '{VLBTIX_PREFIX}%'").fetchone()[0]
    res["vlbtix_images_total"], res["vlbtix_images_not_approved_now"] = total, left
    head = "approve-images (Probelauf, nichts geändert)" if dry_run else "approve-images"
    lines = [f"{head}  ->  {len(imgs)} Bild(er) aus {res['books']} Buch/Büchern "
             + ("würden" if dry_run else "wurden") + f" auf \"{APPROVED}\" gesetzt", "",
             f"Freigabe      {ref}"]
    lines += [f"vorher        {n:>6}  basis: {b[:90]}" for b, n in before.most_common()]
    lines.append(f"VLB-TIX       {total} Bilder gespeichert, davon jetzt ohne Freigabe: {left}")
    if not dry_run and imgs:
        lines.append("Nachweis      alte Notiz + Referenz je Zeile in der Tabelle image_rights_changes")
        lines.append("Danach        send-db lädt diese Bilder mit hoch (geänderte Bücher werden neu geliefert)")
    res["summary_text"] = "\n".join(lines)
    return res
