"""PostgreSQL-only immutability and deferred journal balance enforcement."""

from django.db import migrations


FORWARD_SQL = r"""
CREATE OR REPLACE FUNCTION hesabb_reject_immutable_row() RETURNS trigger AS $$
DECLARE
    parent_status text;
    target_entry_id bigint;
BEGIN
    IF current_setting('hesabb.migrating', true) = 'on' THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_TABLE_NAME = 'ledger_journalline' THEN
        target_entry_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.journal_entry_id ELSE NEW.journal_entry_id END;
        SELECT status INTO parent_status FROM ledger_journalentry WHERE id = target_entry_id;
        IF parent_status = 'draft' THEN
            RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
        END IF;
    END IF;
    RAISE EXCEPTION '% rows are immutable', TG_TABLE_NAME USING ERRCODE = '55000';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER hesabb_audit_immutable BEFORE UPDATE OR DELETE ON core_auditevent
FOR EACH ROW EXECUTE FUNCTION hesabb_reject_immutable_row();
CREATE TRIGGER hesabb_stock_movement_immutable BEFORE UPDATE OR DELETE ON inventory_stockmovement
FOR EACH ROW EXECUTE FUNCTION hesabb_reject_immutable_row();
CREATE TRIGGER hesabb_cash_movement_immutable BEFORE UPDATE OR DELETE ON treasury_cashmovement
FOR EACH ROW EXECUTE FUNCTION hesabb_reject_immutable_row();
CREATE TRIGGER hesabb_journal_line_immutable BEFORE UPDATE OR DELETE ON ledger_journalline
FOR EACH ROW EXECUTE FUNCTION hesabb_reject_immutable_row();

CREATE OR REPLACE FUNCTION hesabb_guard_journal_entry() RETURNS trigger AS $$
BEGIN
    IF current_setting('hesabb.migrating', true) = 'on' THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF OLD.status = 'draft' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Posted/reversed JournalEntry rows cannot be deleted' USING ERRCODE = '55000';
    END IF;
    IF OLD.status IN ('posted', 'reversed') THEN
        IF NOT (
            OLD.status = 'posted' AND NEW.status = 'reversed'
            AND ROW(NEW.id, NEW.business_id, NEW.fiscal_year_id, NEW.number, NEW.effective_date,
                    NEW.created_at, NEW.posted_at, NEW.description, NEW.source_type,
                    NEW.source_id, NEW.entry_role, NEW.rule_code, NEW.generation,
                    NEW.posting_rule_version, NEW.idempotency_key, NEW.payload_hash,
                    NEW.reversed_entry_id, NEW.created_by_id, NEW.posted_by_id)
                IS NOT DISTINCT FROM
                ROW(OLD.id, OLD.business_id, OLD.fiscal_year_id, OLD.number, OLD.effective_date,
                    OLD.created_at, OLD.posted_at, OLD.description, OLD.source_type,
                    OLD.source_id, OLD.entry_role, OLD.rule_code, OLD.generation,
                    OLD.posting_rule_version, OLD.idempotency_key, OLD.payload_hash,
                    OLD.reversed_entry_id, OLD.created_by_id, OLD.posted_by_id)
        ) THEN
            RAISE EXCEPTION 'Posted/reversed JournalEntry rows are immutable' USING ERRCODE = '55000';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER hesabb_journal_entry_immutable BEFORE UPDATE OR DELETE ON ledger_journalentry
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_journal_entry();

CREATE OR REPLACE FUNCTION hesabb_assert_posted_entry_balanced() RETURNS trigger AS $$
DECLARE
    target_entry_id bigint;
    target_status text;
    total_debit numeric;
    total_credit numeric;
BEGIN
    IF TG_TABLE_NAME = 'ledger_journalentry' THEN
        target_entry_id := COALESCE(NEW.id, OLD.id);
    ELSE
        target_entry_id := COALESCE(NEW.journal_entry_id, OLD.journal_entry_id);
    END IF;

    SELECT status INTO target_status FROM ledger_journalentry WHERE id = target_entry_id;
    IF target_status = 'posted' THEN
        SELECT COALESCE(SUM(debit), 0), COALESCE(SUM(credit), 0)
          INTO total_debit, total_credit
          FROM ledger_journalline WHERE journal_entry_id = target_entry_id;
        IF total_debit = 0 OR total_debit <> total_credit THEN
            RAISE EXCEPTION 'Posted JournalEntry % is unbalanced (debit %, credit %)',
                target_entry_id, total_debit, total_credit USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER hesabb_journal_line_balanced
AFTER INSERT OR UPDATE OR DELETE ON ledger_journalline
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION hesabb_assert_posted_entry_balanced();
CREATE CONSTRAINT TRIGGER hesabb_journal_entry_balanced
AFTER INSERT OR UPDATE ON ledger_journalentry
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION hesabb_assert_posted_entry_balanced();
"""

REVERSE_SQL = r"""
DROP TRIGGER IF EXISTS hesabb_journal_entry_balanced ON ledger_journalentry;
DROP TRIGGER IF EXISTS hesabb_journal_line_balanced ON ledger_journalline;
DROP FUNCTION IF EXISTS hesabb_assert_posted_entry_balanced();
DROP TRIGGER IF EXISTS hesabb_journal_entry_immutable ON ledger_journalentry;
DROP FUNCTION IF EXISTS hesabb_guard_journal_entry();
DROP TRIGGER IF EXISTS hesabb_journal_line_immutable ON ledger_journalline;
DROP TRIGGER IF EXISTS hesabb_cash_movement_immutable ON treasury_cashmovement;
DROP TRIGGER IF EXISTS hesabb_stock_movement_immutable ON inventory_stockmovement;
DROP TRIGGER IF EXISTS hesabb_audit_immutable ON core_auditevent;
DROP FUNCTION IF EXISTS hesabb_reject_immutable_row();
"""


def install_triggers(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(FORWARD_SQL)


def remove_triggers(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(REVERSE_SQL)


class Migration(migrations.Migration):
    dependencies = [
        ("ledger", "0001_initial"),
        ("inventory", "0002_stockcount_stockcountline_and_more"),
        ("treasury", "0002_allocation_cashtransaction"),
        ("commerce", "0002_invoice_invoiceline_and_more"),
    ]
    operations = [migrations.RunPython(install_triggers, remove_triggers)]
