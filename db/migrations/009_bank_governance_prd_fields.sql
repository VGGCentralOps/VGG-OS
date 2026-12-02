-- PRD v0.3 P1 register fields: bank institution, account type, purpose (REG-03).
BEGIN;

ALTER TABLE finance.bank_account
  ADD COLUMN IF NOT EXISTS bank_institution text,
  ADD COLUMN IF NOT EXISTS account_type text,
  ADD COLUMN IF NOT EXISTS purpose text;

COMMENT ON COLUMN finance.bank_account.bank_institution IS
  'Canonical bank name from ERP payload or group mapping. Register REG-03 / REG-09.';
COMMENT ON COLUMN finance.bank_account.account_type IS
  'Account type from ERP when supplied (current, savings, domiciliary, fixed deposit, other). REG-04.';
COMMENT ON COLUMN finance.bank_account.purpose IS
  'Account purpose from ERP when supplied. REG-03.';

INSERT INTO core.app_migration (version) VALUES ('009_bank_governance_prd_fields')
ON CONFLICT (version) DO NOTHING;

COMMIT;
