-- BC bank account numbers (B0010 etc.) repeat across companies.
-- Scope governance uniqueness by entity so multi-company sync can store them.
BEGIN;

ALTER TABLE finance.bank_account_governance
  DROP CONSTRAINT IF EXISTS bank_account_governance_bc_account_id_key;

ALTER TABLE finance.bank_account_governance
  ADD COLUMN IF NOT EXISTS entity_id bigint;

UPDATE finance.bank_account_governance g
SET entity_id = a.entity_id
FROM finance.bank_account a
WHERE a.id = g.bank_account_id
  AND g.entity_id IS NULL;

ALTER TABLE finance.bank_account_governance
  ALTER COLUMN entity_id SET NOT NULL;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'bank_account_governance_bank_account_id_entity_id_fkey'
  ) THEN
    ALTER TABLE finance.bank_account_governance
      ADD CONSTRAINT bank_account_governance_bank_account_id_entity_id_fkey
      FOREIGN KEY (bank_account_id, entity_id)
      REFERENCES finance.bank_account(id, entity_id);
  END IF;
END $$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'bank_account_governance_entity_bc_account_id_key'
  ) THEN
    ALTER TABLE finance.bank_account_governance
      ADD CONSTRAINT bank_account_governance_entity_bc_account_id_key
      UNIQUE (entity_id, bc_account_id);
  END IF;
END $$;

COMMENT ON COLUMN finance.bank_account_governance.bc_account_id IS
  'Business Central bank account number/id within one entity. Not globally unique across companies.';

INSERT INTO core.app_migration (version) VALUES ('008_bank_bc_id_entity_unique');

COMMIT;
