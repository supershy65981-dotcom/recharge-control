DROP TRIGGER IF EXISTS trg_card_counters_never_decrease;
DROP TRIGGER IF EXISTS trg_card_usage_insert_consistent;

UPDATE cards
SET use_count = success_count
WHERE use_count <> success_count;

UPDATE reservation_results
SET use_count_after = success_count_after
WHERE use_count_after <> success_count_after;

CREATE TRIGGER trg_card_counters_never_decrease
BEFORE UPDATE OF use_count, success_count, failure_count ON cards
WHEN NEW.use_count < OLD.use_count
  OR NEW.success_count < OLD.success_count
  OR NEW.failure_count < OLD.failure_count
  OR NEW.use_count <> NEW.success_count
BEGIN
    SELECT RAISE(ABORT, 'historical counters cannot decrease or diverge');
END;

CREATE TRIGGER trg_card_usage_insert_consistent
BEFORE INSERT ON cards
WHEN NEW.use_count <> NEW.success_count
  OR NEW.max_use <> NEW.max_success
BEGIN
    SELECT RAISE(ABORT, 'usage counters or max_use alias are inconsistent');
END;
