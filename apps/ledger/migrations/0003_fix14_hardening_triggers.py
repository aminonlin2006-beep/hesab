"""Fix-14: Replace hesabb.migrating GUC bypass with session_user='hesabb_migrator' and guard operational tables."""

from django.db import migrations


FORWARD_SQL = r"""
CREATE OR REPLACE FUNCTION hesabb_reject_immutable_row() RETURNS trigger AS $$
DECLARE
    parent_status text;
    target_entry_id bigint;
BEGIN
    IF session_user = 'hesabb_migrator' THEN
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

CREATE OR REPLACE FUNCTION hesabb_guard_journal_entry() RETURNS trigger AS $$
BEGIN
    IF session_user = 'hesabb_migrator' THEN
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

CREATE OR REPLACE FUNCTION hesabb_guard_status_doc() RETURNS trigger AS $$
BEGIN
    IF session_user = 'hesabb_migrator' THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF OLD.status = 'draft' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Posted/reversed % rows cannot be deleted', TG_TABLE_NAME USING ERRCODE = '55000';
    END IF;
    IF OLD.status <> 'draft' THEN
        IF NOT (OLD.status = 'posted' AND NEW.status = 'reversed') THEN
            RAISE EXCEPTION 'Posted/reversed % rows are immutable', TG_TABLE_NAME USING ERRCODE = '55000';
        END IF;
        IF TG_TABLE_NAME = 'commerce_invoice' THEN
            IF (NEW.business_id, NEW.fiscal_year_id, NEW.invoice_type, NEW.number, NEW.effective_date,
                NEW.party_id, NEW.gross_total_rial, NEW.net_total_rial, NEW.total_cost_rial)
                IS DISTINCT FROM
               (OLD.business_id, OLD.fiscal_year_id, OLD.invoice_type, OLD.number, OLD.effective_date,
                OLD.party_id, OLD.gross_total_rial, OLD.net_total_rial, OLD.total_cost_rial) THEN
                RAISE EXCEPTION 'Posted commerce_invoice financial columns are immutable' USING ERRCODE = '55000';
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION hesabb_guard_invoiceline() RETURNS trigger AS $$
DECLARE
    parent_status text;
    target_inv_id bigint;
BEGIN
    IF session_user = 'hesabb_migrator' THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    target_inv_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.invoice_id ELSE NEW.invoice_id END;
    SELECT status INTO parent_status FROM commerce_invoice WHERE id = target_inv_id;
    IF parent_status <> 'draft' THEN
        RAISE EXCEPTION 'commerce_invoiceline rows on posted/reversed invoices are immutable' USING ERRCODE = '55000';
    END IF;
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION hesabb_guard_allocation() RETURNS trigger AS $$
BEGIN
    IF session_user = 'hesabb_migrator' THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'treasury_allocation rows cannot be deleted' USING ERRCODE = '55000';
    END IF;
    IF NOT (
        OLD.status = 'active' AND NEW.status = 'released'
        AND NEW.released_at IS NOT NULL
        AND length(trim(COALESCE(NEW.release_reason, ''))) > 0
        AND (NEW.business_id, NEW.source_type, NEW.source_id, NEW.target_type, NEW.target_id, NEW.amount_rial)
            IS NOT DISTINCT FROM
            (OLD.business_id, OLD.source_type, OLD.source_id, OLD.target_type, OLD.target_id, OLD.amount_rial)
    ) THEN
        RAISE EXCEPTION 'treasury_allocation rows only allow active->released transition' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS hesabb_invoice_immutable ON commerce_invoice;
CREATE TRIGGER hesabb_invoice_immutable BEFORE UPDATE OR DELETE ON commerce_invoice
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_status_doc();

DROP TRIGGER IF EXISTS hesabb_invoiceline_immutable ON commerce_invoiceline;
CREATE TRIGGER hesabb_invoiceline_immutable BEFORE UPDATE OR DELETE ON commerce_invoiceline
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_invoiceline();

DROP TRIGGER IF EXISTS hesabb_cashtx_immutable ON treasury_cashtransaction;
CREATE TRIGGER hesabb_cashtx_immutable BEFORE UPDATE OR DELETE ON treasury_cashtransaction
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_status_doc();

DROP TRIGGER IF EXISTS hesabb_openingbatch_immutable ON treasury_openingbatch;
CREATE TRIGGER hesabb_openingbatch_immutable BEFORE UPDATE OR DELETE ON treasury_openingbatch
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_status_doc();

DROP TRIGGER IF EXISTS hesabb_openingparty_immutable ON commerce_openingpartybalance;
CREATE TRIGGER hesabb_openingparty_immutable BEFORE UPDATE OR DELETE ON commerce_openingpartybalance
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_status_doc();

DROP TRIGGER IF EXISTS hesabb_partyadj_immutable ON treasury_partyadjustment;
CREATE TRIGGER hesabb_partyadj_immutable BEFORE UPDATE OR DELETE ON treasury_partyadjustment
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_status_doc();

DROP TRIGGER IF EXISTS hesabb_allocation_immutable ON treasury_allocation;
CREATE TRIGGER hesabb_allocation_immutable BEFORE UPDATE OR DELETE ON treasury_allocation
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_allocation();
"""

REVERSE_SQL = r"""
DROP TRIGGER IF EXISTS hesabb_allocation_immutable ON treasury_allocation;
DROP TRIGGER IF EXISTS hesabb_partyadj_immutable ON treasury_partyadjustment;
DROP TRIGGER IF EXISTS hesabb_openingparty_immutable ON commerce_openingpartybalance;
DROP TRIGGER IF EXISTS hesabb_openingbatch_immutable ON treasury_openingbatch;
DROP TRIGGER IF EXISTS hesabb_cashtx_immutable ON treasury_cashtransaction;
DROP TRIGGER IF EXISTS hesabb_invoiceline_immutable ON commerce_invoiceline;
DROP TRIGGER IF EXISTS hesabb_invoice_immutable ON commerce_invoice;
DROP FUNCTION IF EXISTS hesabb_guard_allocation();
DROP FUNCTION IF EXISTS hesabb_guard_invoiceline();
DROP FUNCTION IF EXISTS hesabb_guard_status_doc();
"""


def _apply_forward(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cur:
            cur.execute(FORWARD_SQL)


def _apply_reverse(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cur:
            cur.execute(REVERSE_SQL)


class Migration(migrations.Migration):
    dependencies = [
        ("ledger", "0002_postgresql_integrity_triggers"),
        ("commerce", "0004_provisionalcostsettlement_kind"),
        ("treasury", "0003_alter_allocation_source_type_and_more"),
    ]

    operations = [
        migrations.RunPython(_apply_forward, _apply_reverse),
    ]
