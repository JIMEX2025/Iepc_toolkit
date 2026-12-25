"""Reads Excel/CSV, validates + dedupes addresses, drops risky ones, stores the rest in SQLite."""

from __future__ import annotations

import re
import sqlite3

import pandas as pd

from pipeline import db
from pipeline.email_checks import EMPTY_VALUES, check_domains, check_email, clean_name
from shared import config


def init_db() -> None:
    """Creates / upgrades contacts.db."""
    db.connect().close()


def get_removed_log(limit: int = 50) -> list[dict]:
    with db.session(rows=True) as conn:
        rows = conn.execute(
            "SELECT email, reason, removed_at FROM removed_contacts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


_DUPLICATE = "(reason LIKE 'duplicate%' OR reason LIKE 'already in list%')"
_STAMP = re.compile(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d$")


def _range(column: str, since: str, until: str) -> tuple[list[str], list[str]]:
    where, args = [], []
    for sign, value in ((">=", since), ("<", until)):
        if _STAMP.match(value or ""):
            where.append(f"{column} {sign} ?")
            args.append(value.replace("T", " "))
    return where, args


def removed_report(kind: str, q: str = "", since: str = "", until: str = "",
                   limit: int = 25, offset: int = 0) -> tuple[list[dict], int]:
    """Rows taken out of an upload. kind: 'duplicates' (repeats) or 'wrong' (everything else removed)."""
    where, args = _range("r.removed_at", since, until)
    where.append(_DUPLICATE.replace("reason", "r.reason") if kind == "duplicates"
                 else "NOT " + _DUPLICATE.replace("reason", "r.reason"))
    if q.strip():
        where.append("(LOWER(r.email) LIKE ? OR LOWER(r.reason) LIKE ?)")
        args += [f"%{q.strip().lower()}%"] * 2
    clause = " WHERE " + " AND ".join(where)
    with db.session(rows=True) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM removed_contacts r{clause}", args).fetchone()[0]
        rows = conn.execute(
            "SELECT r.email, COALESCE(c.name, '') AS name, r.reason, r.removed_at FROM removed_contacts r "
            f"LEFT JOIN contacts c ON c.email = r.email{clause} ORDER BY r.id DESC LIMIT ? OFFSET ?",
            args + [max(1, min(limit, 100_000)), max(0, offset)]).fetchall()
    return [dict(r) for r in rows], total


def upload_summary(since: str = "", until: str = "") -> dict:
    """How many contacts were uploaded, repeated and removed in a period."""
    added, a_args = _range("added_at", since, until)
    gone, g_args = _range("removed_at", since, until)
    suffix = lambda w: (" WHERE " + " AND ".join(w)) if w else ""
    with db.session() as conn:
        uploaded = conn.execute(f"SELECT COUNT(*) FROM contacts{suffix(added)}", a_args).fetchone()[0]
        dup = conn.execute(f"SELECT COUNT(*) FROM removed_contacts{suffix(gone + [_DUPLICATE])}", g_args).fetchone()[0]
        wrong = conn.execute(f"SELECT COUNT(*) FROM removed_contacts{suffix(gone + ['NOT ' + _DUPLICATE])}",
                             g_args).fetchone()[0]
    return {"uploaded": uploaded, "duplicates": dup, "wrong": wrong}


def is_valid(email: str) -> bool:
    return check_email(email) is None


def load_excel(path: str) -> pd.DataFrame:
    try:
        df = pd.read_excel(path, engine="openpyxl")
    except Exception:
        try:
            df = pd.read_csv(path)
        except Exception:
            raise ValueError(
                "Could not read this file. Open it in Excel, use File > Save As > Excel Workbook (.xlsx), "
                "then upload the new file."
            )
    cols = {str(c).lower().strip(): c for c in df.columns}
    email_col = next((cols[c] for c in cols if "email" in c or "mail" in c), None)
    name_col = next((cols[c] for c in cols if "name" in c and "user" not in c), None)
    if not email_col:
        raise ValueError("No email column found in the file (the header should contain the word 'email').")
    df = df.rename(columns={email_col: "email"})
    df["name"] = df[name_col] if name_col and name_col != email_col else ""
    return df[["email", "name"]]


def clean_and_store(excel_path: str, verify_mx: bool | None = None) -> dict:
    from pipeline import suppression  # local import avoids a circular import

    if verify_mx is None:
        verify_mx = config.get("VERIFY_MX", "true").lower() not in ("0", "false", "no")

    with db.session() as conn:  # the whole upload is saved together, or not at all
        df = load_excel(excel_path)
        df["email"] = df["email"].astype(str).str.strip().str.lower()
        df = df[~df["email"].isin(EMPTY_VALUES)]

        seen: set[str] = set()
        removed: list[tuple[str, str]] = []
        candidates: list[tuple[str, str]] = []

        for email, name in zip(df["email"], df["name"]):
            if email in seen:
                removed.append((email, "duplicate in file"))
                continue
            seen.add(email)
            reason = check_email(email)
            if reason:
                removed.append((email, reason))
                continue
            if suppression.is_suppressed(email, conn):
                removed.append((email, "suppressed (unsubscribed / bounced / complained)"))
                continue
            candidates.append((email, clean_name(name)))

        if verify_mx and candidates:
            results = check_domains({e.split("@", 1)[1] for e, _ in candidates})
            kept = []
            for email, name in candidates:
                if results.get(email.split("@", 1)[1]) is False:
                    removed.append((email, "domain has no mail server (would bounce)"))
                else:
                    kept.append((email, name))
            candidates = kept

        inserted = 0
        for email, name in candidates:
            try:
                conn.execute("INSERT INTO contacts (email, name) VALUES (?, ?)", (email, name))
                inserted += 1
            except sqlite3.IntegrityError:
                removed.append((email, "already in list from earlier upload"))

        for email, reason in removed:
            conn.execute("INSERT INTO removed_contacts (email, reason) VALUES (?, ?)", (email, reason))

    breakdown: dict[str, int] = {}
    for _, reason in removed:
        breakdown[reason] = breakdown.get(reason, 0) + 1
    return {
        "total_rows": len(df),
        "valid": len(candidates),
        "new_inserted": inserted,
        "removed_count": len(removed),
        "removed_breakdown": breakdown,
    }


if __name__ == "__main__":
    import sys

    print(clean_and_store(sys.argv[1] if len(sys.argv) > 1 else "data/contacts_raw.xlsx"))
