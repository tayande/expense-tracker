"""One-time conversion of expenses.amount from FLOAT to NUMERIC(12, 2).

Run it ONCE against your live Postgres database. It is safe to run more
than once: if the column is already converted, it says so and stops.

    # 1. Dry run: backs up, checks, and shows what would happen. Changes nothing.
    DATABASE_URL="postgresql://..." python migrate_amount_to_numeric.py

    # 2. Real run: same checks, then converts the column.
    DATABASE_URL="postgresql://..." python migrate_amount_to_numeric.py --apply

Safety features:
  * Writes a CSV backup of every expense before doing anything else.
  * Refuses to run if any amount can't be converted (e.g. "NaN" left over
    from before the amount-validation fix) and lists those rows.
  * Converts inside a transaction, then re-checks the row count and total.
    If anything doesn't match, everything is rolled back (undone).
"""
import csv
import os
import sys
from datetime import datetime
from decimal import Decimal

from sqlalchemy import create_engine, text

TARGET_TYPE = "numeric(12,2)"
LARGEST = Decimal("9999999999.99")   # biggest value NUMERIC(12, 2) can hold


def fail(message):
    print(f"\nSTOPPED: {message}")
    sys.exit(1)


def get_database_url():
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        fail(
            "DATABASE_URL is not set.\n"
            "Set it to your Render Postgres *External* Database URL, e.g.\n"
            '  DATABASE_URL="postgresql://..." python migrate_amount_to_numeric.py'
        )
    # Same fix-up the app does in config.py
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    return url


def column_type(conn):
    return conn.execute(text("""
        SELECT format_type(a.atttypid, a.atttypmod)
        FROM pg_attribute a
        WHERE a.attrelid = 'expenses'::regclass AND a.attname = 'amount'
    """)).scalar()


def write_backup(conn):
    # extra_float_digits = 3 prints every float with full precision
    conn.execute(text("SET LOCAL extra_float_digits = 3"))
    rows = conn.execute(text("""
        SELECT id, owner_id, amount::text, category, note, expense_date
        FROM expenses ORDER BY id
    """)).all()
    filename = f"expenses_backup_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "owner_id", "amount", "category", "note", "expense_date"])
        writer.writerows(rows)
    return filename, len(rows)


def main():
    apply = "--apply" in sys.argv
    engine = create_engine(get_database_url())

    if engine.dialect.name != "postgresql":
        print(
            f"This database is {engine.dialect.name}, not Postgres.\n"
            "No conversion is needed: SQLite stores numbers flexibly and the new\n"
            "code reads existing amounts correctly. Nothing to do."
        )
        return

    print(f"Mode: {'APPLY (will change the database)' if apply else 'DRY RUN (no changes)'}")

    with engine.begin() as conn:      # one transaction: all-or-nothing
        current = column_type(conn)
        if current is None:
            fail("No expenses.amount column found. Is this the right database?")
        print(f"Current column type: {current}")
        if current == TARGET_TYPE:
            print("Already converted. Nothing to do.")
            return

        # --- 1. Backup -----------------------------------------------------
        backup_file, row_count = write_backup(conn)
        print(f"Backup written: {backup_file} ({row_count} expenses)")

        # --- 2. Check every value can be converted --------------------------
        bad = conn.execute(text("""
            SELECT id, amount::text FROM expenses
            WHERE amount = 'NaN'::float8
               OR amount IN ('Infinity'::float8, '-Infinity'::float8)
               OR abs(amount) > :largest
            ORDER BY id
        """), {"largest": LARGEST}).all()
        if bad:
            listing = "\n".join(f"  id {i}: {a}" for i, a in bad)
            fail(
                f"{len(bad)} expense(s) have amounts that can't be stored as money:\n"
                f"{listing}\n"
                "These come from before the amount validation was added. Fix or\n"
                "delete them in the app (or ask for help), then run this again."
            )

        # --- 3. Preview ------------------------------------------------------
        before_total, after_total, changed = conn.execute(text("""
            SELECT COALESCE(sum(amount::numeric), 0),
                   COALESCE(sum(round(amount::numeric, 2)), 0),
                   count(*) FILTER (WHERE amount::numeric <> round(amount::numeric, 2))
            FROM expenses
        """)).one()
        print(f"Total of all amounts now:          {before_total}")
        print(f"Total after conversion:            {after_total}")
        print(f"Amounts that get rounded to cents: {changed}")
        if changed:
            examples = conn.execute(text("""
                SELECT id, amount::numeric, round(amount::numeric, 2)
                FROM expenses WHERE amount::numeric <> round(amount::numeric, 2)
                ORDER BY id LIMIT 5
            """)).all()
            for i, old, new in examples:
                print(f"  id {i}: {old} -> {new}")

        if not apply:
            print("\nDry run finished. Nothing was changed.")
            print("If the numbers above look right, run again with --apply.")
            return

        # --- 4. Convert ----------------------------------------------------------
        # Don't wait forever if the live app is holding a lock on the table
        conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        conn.execute(text("""
            ALTER TABLE expenses
            ALTER COLUMN amount TYPE NUMERIC(12, 2)
            USING round(amount::numeric, 2)
        """))

        # --- 5. Verify before committing ------------------------------------------
        new_type = column_type(conn)
        new_count, new_total = conn.execute(text(
            "SELECT count(*), COALESCE(sum(amount), 0) FROM expenses"
        )).one()
        if new_type != TARGET_TYPE or new_count != row_count or new_total != after_total:
            # Raising inside engine.begin() rolls the whole transaction back
            raise RuntimeError(
                f"Verification failed (type={new_type}, rows={new_count}/{row_count}, "
                f"total={new_total}/{after_total}). All changes were undone."
            )

    print(f"\nDone. Column is now {TARGET_TYPE}; {new_count} expenses, total {new_total}.")
    print(f"Keep {backup_file} somewhere safe for a while, and don't commit it to Git.")


if __name__ == "__main__":
    main()
