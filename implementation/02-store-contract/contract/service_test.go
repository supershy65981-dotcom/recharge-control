package contract

import (
	"context"
	"errors"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestInventoryForQuantityUsesDerivedAvailableCount(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 3)

	for _, test := range []struct {
		quantity int
		want     bool
	}{
		{quantity: 1, want: true},
		{quantity: 3, want: true},
		{quantity: 4, want: false},
	} {
		got, err := f.service.InventoryForQuantity(context.Background(), ProductID("product-plus"), test.quantity)
		if err != nil {
			t.Fatalf("quantity %d inventory failed: %v", test.quantity, err)
		}
		if got.RequestedQuantity != test.quantity || got.ValidAvailableUnlocked != 3 || got.CanReserve != test.want || got.Category != CategoryPlus || got.SourceID != SourcePlus {
			t.Fatalf("quantity %d inventory=%#v", test.quantity, got)
		}
	}
	for _, quantity := range []int{0, -1} {
		if _, err := f.service.InventoryForQuantity(context.Background(), ProductID("product-plus"), quantity); !errors.Is(err, ErrInvalidInput) {
			t.Fatalf("quantity %d error=%v, want %v", quantity, err, ErrInvalidInput)
		}
	}
}

func TestStoreFulfillmentNoteIsExactUTF8(t *testing.T) {
	want := []byte{
		0xe5, 0x95, 0x86, 0xe5, 0x9f, 0x8e, 0xe8, 0x87, 0xaa,
		0xe5, 0x8a, 0xa8, 0xe5, 0x8f, 0x91, 0xe8, 0xb4, 0xa7,
	}
	if got := []byte(StoreFulfillmentNote); !reflect.DeepEqual(got, want) {
		t.Fatalf("store fulfillment note bytes=% X, want=% X", got, want)
	}
}

func TestCreateOrderReservesOneOrderedBatchForFiveMinutes(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("batch-order"), ProductID("product-pro-5x"), 3)
	if err != nil {
		t.Fatal(err)
	}
	if order.State != OrderAwaitingFinalPayment || order.Quantity != 3 {
		t.Fatalf("order state/quantity=%s/%d", order.State, order.Quantity)
	}
	if !order.ExpiresAt.Equal(f.now.Add(ReservationTTL)) || order.ExpiresAt.Sub(order.CreatedAt) != 5*time.Minute {
		t.Fatalf("reservation interval=%s, want %s", order.ExpiresAt.Sub(order.CreatedAt), ReservationTTL)
	}
	if order.Lock.Category != CategoryPro5x || order.Lock.SourceID != SourcePro5x || order.Lock.Quantity != 3 || order.Lock.Generation != 1 {
		t.Fatalf("reservation=%#v", order.Lock)
	}
	assertUniqueRefs(t, order.Lock.CDKRefs, 3)
	if available := f.cdks.availableCount(SourcePro5x); available != 5 {
		t.Fatalf("available=%d, want 5", available)
	}
	stats := f.cdks.snapshotStats()
	if stats.ReserveTransitions != 1 {
		t.Fatalf("reserve transitions=%d, want 1", stats.ReserveTransitions)
	}
}

func TestCreateOrderValidatesQuantityAndCanonicalExpiry(t *testing.T) {
	f := newFixture()
	for _, quantity := range []int{0, -2} {
		_, err := f.service.CreateOrder(context.Background(), CreateOrderCommand{
			OrderID: OrderID("invalid-quantity"), ProductID: ProductID("product-plus"), Quantity: quantity, CreatedAt: f.now,
		})
		if !errors.Is(err, ErrInvalidInput) {
			t.Fatalf("quantity %d error=%v, want %v", quantity, err, ErrInvalidInput)
		}
	}
	_, err := f.service.CreateOrder(context.Background(), CreateOrderCommand{
		OrderID: OrderID("wrong-ttl"), ProductID: ProductID("product-plus"), Quantity: 2,
		CreatedAt: f.now, ExpiresAt: f.now.Add(ReservationTTL + time.Second),
	})
	if !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("wrong TTL error=%v, want %v", err, ErrInvalidInput)
	}
	if stats := f.cdks.snapshotStats(); stats.ReserveCalls != 0 {
		t.Fatalf("invalid requests reached 01: %#v", stats)
	}
}

func TestCreateOrderIdempotencyIncludesQuantityAndReturnsSameBatch(t *testing.T) {
	f := newFixture()
	first, err := f.create(OrderID("idempotent-batch"), ProductID("product-plus"), 3)
	if err != nil {
		t.Fatal(err)
	}
	second, err := f.create(OrderID("idempotent-batch"), ProductID("product-plus"), 3)
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(first, second) {
		t.Fatalf("idempotent create changed batch: first=%#v second=%#v", first, second)
	}
	_, err = f.create(OrderID("idempotent-batch"), ProductID("product-plus"), 2)
	if !errors.Is(err, ErrIdempotencyConflict) {
		t.Fatalf("quantity-changing replay error=%v, want %v", err, ErrIdempotencyConflict)
	}
	stats := f.cdks.snapshotStats()
	if stats.ReserveTransitions != 1 || f.cdks.availableCount(SourcePlus) != 5 {
		t.Fatalf("stats=%#v available=%d", stats, f.cdks.availableCount(SourcePlus))
	}
}

func TestInsufficientInventoryRejectsTheWholeBatch(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 2)
	_, err := f.create(OrderID("sold-out-batch"), ProductID("product-plus"), 3)
	if !errors.Is(err, ErrSoldOut) {
		t.Fatalf("error=%v, want %v", err, ErrSoldOut)
	}
	if got := f.cdks.availableCount(SourcePlus); got != 2 {
		t.Fatalf("partial reservation changed inventory to %d", got)
	}
	persisted, err := f.orders.Get(context.Background(), OrderID("sold-out-batch"))
	if err != nil || persisted.State != OrderSoldOut {
		t.Fatalf("sold-out fingerprint was not retained: order=%#v err=%v", persisted, err)
	}
	f.cdks.setAvailable(SourcePlus, 5)
	if _, err := f.create(OrderID("sold-out-batch"), ProductID("product-plus"), 3); !errors.Is(err, ErrSoldOut) {
		t.Fatalf("same fingerprint changed definitive sold-out result: %v", err)
	}
	if _, err := f.create(OrderID("sold-out-batch"), ProductID("product-plus"), 2); !errors.Is(err, ErrIdempotencyConflict) {
		t.Fatalf("changed sold-out fingerprint error=%v, want %v", err, ErrIdempotencyConflict)
	}
	if stats := f.cdks.snapshotStats(); stats.ReserveCalls != 1 {
		t.Fatalf("sold-out replay reached 01: %#v", stats)
	}
	if _, err := f.create(OrderID("new-after-restock"), ProductID("product-plus"), 3); err != nil {
		t.Fatalf("new order after restock failed: %v", err)
	}
}

func TestSoldOutCommittedWriteErrorReconcilesTheDurableResult(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 1)
	f.orders.setFailMarkSoldOutAfterPersistOnce()

	if _, err := f.create(OrderID("sold-out-uncertain"), ProductID("product-plus"), 2); !errors.Is(err, ErrSoldOut) {
		t.Fatalf("uncertain committed sold-out error=%v, want %v", err, ErrSoldOut)
	}
	f.cdks.setAvailable(SourcePlus, 5)
	if _, err := f.create(OrderID("sold-out-uncertain"), ProductID("product-plus"), 2); !errors.Is(err, ErrSoldOut) {
		t.Fatalf("committed sold-out replay error=%v, want %v", err, ErrSoldOut)
	}
	if stats := f.cdks.snapshotStats(); stats.ReserveCalls != 1 || stats.ReserveTransitions != 0 {
		t.Fatalf("committed sold-out replay reached 01: %#v", stats)
	}
}

func TestSoldOutOrderHasNoFulfillmentFactsOrFinalEventSideEffects(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 0)
	orderID := OrderID("sold-out-no-facts")
	if _, err := f.create(orderID, ProductID("product-plus"), 1); !errors.Is(err, ErrSoldOut) {
		t.Fatalf("create error=%v, want %v", err, ErrSoldOut)
	}
	facts, err := f.facts.FactsForOrder(context.Background(), orderID)
	if err != nil || len(facts) != 0 {
		t.Fatalf("sold-out facts=%#v err=%v", facts, err)
	}
	if _, err := f.adapter.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: EventID("sold-out-success"), OrderID: orderID, FinalizedAt: f.now.Add(time.Minute),
	}); !errors.Is(err, ErrStateConflict) {
		t.Fatalf("sold-out success error=%v, want %v", err, ErrStateConflict)
	}
	if _, err := f.adapter.FinalPaymentExpired(context.Background(), FinalPaymentExpired{
		EventID: EventID("sold-out-expiry"), OrderID: orderID, FinalizedAt: f.now.Add(ReservationTTL),
	}); !errors.Is(err, ErrStateConflict) {
		t.Fatalf("sold-out expiry error=%v, want %v", err, ErrStateConflict)
	}
	if f.orders.eventCount() != 0 {
		t.Fatalf("sold-out final facts changed event count to %d", f.orders.eventCount())
	}
}

func TestUncommittedSoldOutWriteDoesNotExposeADefinitiveResult(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 1)
	f.orders.setFailMarkSoldOutBeforePersistOnce()

	if _, err := f.create(OrderID("sold-out-uncommitted"), ProductID("product-plus"), 2); !errors.Is(err, ErrPersistence) {
		t.Fatalf("uncommitted sold-out error=%v, want %v", err, ErrPersistence)
	}
	f.cdks.setAvailable(SourcePlus, 5)
	created, err := f.create(OrderID("sold-out-uncommitted"), ProductID("product-plus"), 2)
	if err != nil || created.State != OrderAwaitingFinalPayment {
		t.Fatalf("retry after uncommitted result: order=%#v err=%v", created, err)
	}
}

func TestConcurrentOrdersNeverPartiallyReserveTheLastBatch(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 5)
	type result struct {
		order StoreOrder
		err   error
	}
	results := make(chan result, 2)
	for _, orderID := range []OrderID{"competitor-a", "competitor-b"} {
		go func(id OrderID) {
			order, err := f.create(id, ProductID("product-plus"), 4)
			results <- result{order: order, err: err}
		}(orderID)
	}
	var success, soldOut int
	for range 2 {
		result := <-results
		switch {
		case result.err == nil:
			success++
			assertUniqueRefs(t, result.order.Lock.CDKRefs, 4)
		case errors.Is(result.err, ErrSoldOut):
			soldOut++
		default:
			t.Fatalf("unexpected concurrent result: %v", result.err)
		}
	}
	if success != 1 || soldOut != 1 || f.cdks.availableCount(SourcePlus) != 1 {
		t.Fatalf("success=%d soldOut=%d available=%d", success, soldOut, f.cdks.availableCount(SourcePlus))
	}
}

func TestReservationCommittedWriteErrorReconcilesTheSameBatch(t *testing.T) {
	f := newFixture()
	f.orders.setFailMarkReservedAfterPersistOnce()
	order, err := f.create(OrderID("reserve-retry"), ProductID("product-plus"), 3)
	if err != nil {
		t.Fatal(err)
	}
	assertUniqueRefs(t, order.Lock.CDKRefs, 3)
	stats := f.cdks.snapshotStats()
	if stats.ReserveCalls != 1 || stats.ReserveTransitions != 1 || f.cdks.availableCount(SourcePlus) != 5 {
		t.Fatalf("stats=%#v available=%d", stats, f.cdks.availableCount(SourcePlus))
	}
}

func TestFinalSuccessIssuesAndRevealsTheSameOrderedBatch(t *testing.T) {
	f := newFixture()
	created, err := f.create(OrderID("paid-batch"), ProductID("product-plus"), 3)
	if err != nil {
		t.Fatal(err)
	}
	event := FinalPaymentSucceeded{EventID: EventID("paid-event"), OrderID: created.ID, FinalizedAt: f.now.Add(time.Minute)}
	first, err := f.adapter.FinalPaymentSucceeded(context.Background(), event)
	if err != nil {
		t.Fatal(err)
	}
	second, err := f.adapter.FinalPaymentSucceeded(context.Background(), event)
	if err != nil {
		t.Fatal(err)
	}
	if StoreFulfillmentNote != "商城自动发货" || !sameCDKRefs(first.IssuedBatch.CDKRefs, created.Lock.CDKRefs) || !reflect.DeepEqual(first, second) || first.IssuedBatch.RegistrationNote != StoreFulfillmentNote {
		t.Fatalf("issued batch mismatch: created=%#v first=%#v second=%#v", created.Lock, first, second)
	}
	view1, err := f.service.ViewIssuedOrder(context.Background(), ViewIssuedOrderRequest{
		OrderID: created.ID, AuthorizationDecisionRef: AuthorizationDecisionRef("synthetic-allow"),
	})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{
		"AbC-plus-paid-batch-1-1",
		"AbC-plus-paid-batch-1-2",
		"AbC-plus-paid-batch-1-3",
	}
	if got := view1.CDKsForCustomer(); !reflect.DeepEqual(got, want) {
		t.Fatalf("revealed=%q want=%q", got, want)
	}
	mutated := view1.CDKsForCustomer()
	mutated[0] = "changed"
	view2, err := f.service.ViewIssuedOrder(context.Background(), ViewIssuedOrderRequest{
		OrderID: created.ID, AuthorizationDecisionRef: AuthorizationDecisionRef("synthetic-allow"),
	})
	if err != nil || !reflect.DeepEqual(view2.CDKsForCustomer(), want) {
		t.Fatalf("reopen changed batch: view=%q err=%v", view2.CDKsForCustomer(), err)
	}
	stats := f.cdks.snapshotStats()
	if stats.IssueTransitions != 1 || stats.RevealCalls != 2 {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestIssuedCommittedWriteErrorReconcilesWithoutAnotherBatch(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("issue-retry"), ProductID("product-pro-5x"), 2)
	if err != nil {
		t.Fatal(err)
	}
	f.orders.setFailMarkIssuedAfterPersistOnce()
	event := FinalPaymentSucceeded{EventID: EventID("issue-retry-event"), OrderID: order.ID, FinalizedAt: f.now.Add(time.Minute)}
	issued, err := f.adapter.FinalPaymentSucceeded(context.Background(), event)
	if err != nil {
		t.Fatal(err)
	}
	if !sameCDKRefs(issued.IssuedBatch.CDKRefs, order.Lock.CDKRefs) {
		t.Fatalf("uncertain write changed batch: %#v", issued.IssuedBatch)
	}
	if stats := f.cdks.snapshotStats(); stats.IssueReservedCalls != 1 || stats.IssueTransitions != 1 {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestPrematureFinalExpiryIsRejectedWithoutSideEffects(t *testing.T) {
	for _, delta := range []time.Duration{-time.Nanosecond, -time.Second} {
		t.Run(delta.String(), func(t *testing.T) {
			f := newFixture()
			order, err := f.create(OrderID("premature-"+delta.String()), ProductID("product-plus"), 2)
			if err != nil {
				t.Fatal(err)
			}
			before := f.cdks.snapshotStats()
			available := f.cdks.availableCount(SourcePlus)
			_, err = f.adapter.FinalPaymentExpired(context.Background(), FinalPaymentExpired{
				EventID: EventID("premature-event-" + delta.String()), OrderID: order.ID, FinalizedAt: order.ExpiresAt.Add(delta),
			})
			if !errors.Is(err, ErrPrematureRelease) {
				t.Fatalf("error=%v, want %v", err, ErrPrematureRelease)
			}
			persisted, getErr := f.orders.Get(context.Background(), order.ID)
			if getErr != nil || persisted.State != OrderAwaitingFinalPayment || !reflect.DeepEqual(before, f.cdks.snapshotStats()) || f.cdks.availableCount(SourcePlus) != available || f.orders.eventCount() != 0 {
				t.Fatalf("premature release changed state: order=%#v getErr=%v before=%#v after=%#v available=%d events=%d", persisted, getErr, before, f.cdks.snapshotStats(), f.cdks.availableCount(SourcePlus), f.orders.eventCount())
			}
		})
	}
}

func TestFinalExpiryReleasesTheWholeBatchExactlyOnce(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePro20x, 4)
	order, err := f.create(OrderID("released-batch"), ProductID("product-pro-20x"), 3)
	if err != nil {
		t.Fatal(err)
	}
	event := FinalPaymentExpired{EventID: EventID("release-event"), OrderID: order.ID, FinalizedAt: order.ExpiresAt}
	first, err := f.adapter.FinalPaymentExpired(context.Background(), event)
	if err != nil {
		t.Fatal(err)
	}
	second, err := f.adapter.FinalPaymentExpired(context.Background(), event)
	if err != nil {
		t.Fatal(err)
	}
	if first.State != OrderReleased || !reflect.DeepEqual(first, second) || f.cdks.availableCount(SourcePro20x) != 4 {
		t.Fatalf("release first=%#v second=%#v available=%d", first, second, f.cdks.availableCount(SourcePro20x))
	}
	stats := f.cdks.snapshotStats()
	if stats.ReleaseCalls != 1 || stats.ReleaseTransitions != 1 {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestReleasedCommittedWriteErrorReconcilesWithoutReleasingTwice(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("release-retry"), ProductID("product-plus"), 2)
	if err != nil {
		t.Fatal(err)
	}
	f.orders.setFailMarkReleasedAfterPersistOnce()
	event := FinalPaymentExpired{EventID: EventID("release-retry-event"), OrderID: order.ID, FinalizedAt: order.ExpiresAt}
	released, err := f.adapter.FinalPaymentExpired(context.Background(), event)
	if err != nil || released.State != OrderReleased {
		t.Fatal(err)
	}
	stats := f.cdks.snapshotStats()
	if stats.ReleaseCalls != 1 || stats.ReleaseTransitions != 1 || f.cdks.availableCount(SourcePlus) != 8 {
		t.Fatalf("stats=%#v available=%d", stats, f.cdks.availableCount(SourcePlus))
	}
}

func TestLateSuccessReacquiresCurrentInventoryAndIsIdempotent(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 5)
	order, err := f.create(OrderID("late-paid"), ProductID("product-plus"), 3)
	if err != nil {
		t.Fatal(err)
	}
	_, err = f.adapter.FinalPaymentExpired(context.Background(), FinalPaymentExpired{
		EventID: EventID("late-release"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	})
	if err != nil {
		t.Fatal(err)
	}
	if got := f.cdks.availableCount(SourcePlus); got != 5 {
		t.Fatalf("released inventory=%d, want 5", got)
	}
	event := FinalPaymentSucceeded{EventID: EventID("late-success"), OrderID: order.ID, FinalizedAt: order.ExpiresAt.Add(time.Minute)}
	first, err := f.adapter.FinalPaymentSucceeded(context.Background(), event)
	if err != nil {
		t.Fatal(err)
	}
	second, err := f.adapter.FinalPaymentSucceeded(context.Background(), event)
	if err != nil {
		t.Fatal(err)
	}
	if first.State != OrderIssued || first.IssuedBatch.Generation != order.Lock.Generation+1 || first.IssuedBatch.BatchRef == order.Lock.BatchRef || sameCDKRefs(first.IssuedBatch.CDKRefs, order.Lock.CDKRefs) || !reflect.DeepEqual(first, second) {
		t.Fatalf("late issue did not bind one new batch: first=%#v second=%#v", first, second)
	}
	if first.IssuedBatch.RegistrationNote != StoreFulfillmentNote || f.cdks.availableCount(SourcePlus) != 2 {
		t.Fatalf("note=%q available=%d", first.IssuedBatch.RegistrationNote, f.cdks.availableCount(SourcePlus))
	}
	view, err := f.service.ViewIssuedOrder(context.Background(), ViewIssuedOrderRequest{
		OrderID: order.ID, AuthorizationDecisionRef: AuthorizationDecisionRef("synthetic-allow"),
	})
	if err != nil {
		t.Fatal(err)
	}
	wantSecrets := []string{
		"AbC-plus-late-paid-2-1",
		"AbC-plus-late-paid-2-2",
		"AbC-plus-late-paid-2-3",
	}
	if got := view.CDKsForCustomer(); !reflect.DeepEqual(got, wantSecrets) {
		t.Fatalf("late customer batch=%q want=%q", got, wantSecrets)
	}
	stats := f.cdks.snapshotStats()
	if stats.AcquireIssueCalls != 1 || stats.IssueTransitions != 1 || stats.RevealCalls != 1 {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestLateIssueCommittedWriteErrorReconcilesTheReacquiredBatch(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("late-issue-uncertain"), ProductID("product-pro-5x"), 2)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.adapter.FinalPaymentExpired(context.Background(), FinalPaymentExpired{
		EventID: EventID("late-issue-release"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	}); err != nil {
		t.Fatal(err)
	}
	f.orders.setFailMarkIssuedAfterPersistOnce()
	issued, err := f.adapter.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: EventID("late-issue-success"), OrderID: order.ID, FinalizedAt: order.ExpiresAt.Add(time.Second),
	})
	if err != nil {
		t.Fatal(err)
	}
	if issued.State != OrderIssued || issued.IssuedBatch.Generation != 2 || sameCDKRefs(issued.IssuedBatch.CDKRefs, order.Lock.CDKRefs) {
		t.Fatalf("issued=%#v", issued)
	}
	if stats := f.cdks.snapshotStats(); stats.AcquireIssueCalls != 1 || stats.IssueTransitions != 1 {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestLateSuccessInventoryShortageIsAtomicAndRetriable(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 3)
	order, err := f.create(OrderID("late-shortage"), ProductID("product-plus"), 3)
	if err != nil {
		t.Fatal(err)
	}
	_, err = f.adapter.FinalPaymentExpired(context.Background(), FinalPaymentExpired{
		EventID: EventID("shortage-release"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	})
	if err != nil {
		t.Fatal(err)
	}
	f.cdks.setAvailable(SourcePlus, 2)
	event := FinalPaymentSucceeded{EventID: EventID("shortage-success"), OrderID: order.ID, FinalizedAt: order.ExpiresAt.Add(time.Minute)}
	if _, err := f.adapter.FinalPaymentSucceeded(context.Background(), event); !errors.Is(err, ErrReacquireUnavailable) {
		t.Fatalf("shortage error=%v, want %v", err, ErrReacquireUnavailable)
	}
	if got := f.cdks.availableCount(SourcePlus); got != 2 {
		t.Fatalf("partial late acquisition changed inventory to %d", got)
	}
	persisted, err := f.orders.Get(context.Background(), order.ID)
	if err != nil || persisted.State != OrderReleased || len(persisted.IssuedBatch.CDKRefs) != 0 {
		t.Fatalf("shortage persisted=%#v err=%v", persisted, err)
	}
	f.cdks.setAvailable(SourcePlus, 3)
	issued, err := f.adapter.FinalPaymentSucceeded(context.Background(), event)
	if err != nil {
		t.Fatalf("same success event did not retry after restock: %v", err)
	}
	if issued.State != OrderIssued || len(issued.IssuedBatch.CDKRefs) != 3 || f.cdks.availableCount(SourcePlus) != 0 {
		t.Fatalf("issued=%#v available=%d", issued, f.cdks.availableCount(SourcePlus))
	}
}

func TestSuccessReacquiresWhenResourceReleaseOutranOrderPersistence(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("release-uncertain"), ProductID("product-plus"), 2)
	if err != nil {
		t.Fatal(err)
	}
	release := FinalPaymentExpired{
		EventID: EventID("release-uncertain-event"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	}
	f.orders.setFailMarkReleasedBeforePersistOnce()
	if _, err := f.adapter.FinalPaymentExpired(context.Background(), release); err == nil {
		t.Fatal("release persistence failure was not returned")
	}
	success := FinalPaymentSucceeded{
		EventID: EventID("success-during-release"), OrderID: order.ID, FinalizedAt: order.ExpiresAt.Add(time.Minute),
	}
	issued, err := f.adapter.FinalPaymentSucceeded(context.Background(), success)
	if err != nil {
		t.Fatalf("success did not independently recover the released resource: %v", err)
	}
	if issued.State != OrderIssued || issued.IssuedBatch.Generation != 2 || len(issued.IssuedBatch.CDKRefs) != 2 {
		t.Fatalf("issued=%#v", issued)
	}
	stats := f.cdks.snapshotStats()
	if stats.ReleaseTransitions != 1 || stats.IssueTransitions != 1 {
		t.Fatalf("stats=%#v", stats)
	}
	facts, err := f.facts.FactsForOrder(context.Background(), order.ID)
	if err != nil {
		t.Fatal(err)
	}
	wantKinds := []FulfillmentFactKind{FulfillmentReserved, FulfillmentReleased, FulfillmentReserved, FulfillmentIssued}
	if len(facts) != len(wantKinds) {
		t.Fatalf("facts=%#v", facts)
	}
	for index, want := range wantKinds {
		if facts[index].Kind != want {
			t.Fatalf("fact %d kind=%q want=%q", index, facts[index].Kind, want)
		}
	}
}

func TestConcurrentLateSuccessAcquiresOneNewBatch(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("concurrent-late"), ProductID("product-pro-20x"), 3)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.adapter.FinalPaymentExpired(context.Background(), FinalPaymentExpired{
		EventID: EventID("concurrent-late-release"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	}); err != nil {
		t.Fatal(err)
	}
	event := FinalPaymentSucceeded{
		EventID: EventID("concurrent-late-success"), OrderID: order.ID, FinalizedAt: order.ExpiresAt.Add(time.Minute),
	}
	type result struct {
		order StoreOrder
		err   error
	}
	results := make(chan result, 2)
	for range 2 {
		go func() {
			issued, err := f.adapter.FinalPaymentSucceeded(context.Background(), event)
			results <- result{order: issued, err: err}
		}()
	}
	var first []CDKRef
	for range 2 {
		result := <-results
		if result.err != nil {
			t.Fatalf("concurrent late success failed: %v", result.err)
		}
		if first == nil {
			first = result.order.IssuedBatch.CDKRefs
		} else if !sameCDKRefs(first, result.order.IssuedBatch.CDKRefs) {
			t.Fatalf("late success batches differ: %q vs %q", first, result.order.IssuedBatch.CDKRefs)
		}
	}
	stats := f.cdks.snapshotStats()
	if stats.IssueTransitions != 1 {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestConcurrentSuccessAndExpiryFinishWithOneWholeIssuedBatch(t *testing.T) {
	f := newFixture()
	f.cdks.setAvailable(SourcePlus, 6)
	order, err := f.create(OrderID("success-expiry-race"), ProductID("product-plus"), 3)
	if err != nil {
		t.Fatal(err)
	}
	success := FinalPaymentSucceeded{
		EventID: EventID("race-success"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	}
	expiry := FinalPaymentExpired{
		EventID: EventID("race-expiry"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	}
	errorsCh := make(chan error, 2)
	go func() {
		_, err := f.adapter.FinalPaymentSucceeded(context.Background(), success)
		errorsCh <- err
	}()
	go func() {
		_, err := f.adapter.FinalPaymentExpired(context.Background(), expiry)
		errorsCh <- err
	}()
	for range 2 {
		err := <-errorsCh
		if err != nil && !errors.Is(err, ErrFinalStateConflict) && !errors.Is(err, ErrReservationReleased) {
			t.Fatalf("unexpected race error: %v", err)
		}
	}
	persisted, err := f.orders.Get(context.Background(), order.ID)
	if err != nil {
		t.Fatal(err)
	}
	if persisted.State == OrderReleased {
		persisted, err = f.adapter.FinalPaymentSucceeded(context.Background(), success)
		if err != nil {
			t.Fatalf("success replay after release failed: %v", err)
		}
	}
	if persisted.State != OrderIssued || len(persisted.IssuedBatch.CDKRefs) != 3 || f.cdks.availableCount(SourcePlus) != 3 {
		t.Fatalf("persisted=%#v available=%d", persisted, f.cdks.availableCount(SourcePlus))
	}
	assertUniqueRefs(t, persisted.IssuedBatch.CDKRefs, 3)
}

func TestExpiryAfterSuccessCannotReleaseIssuedCDKs(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("success-first"), ProductID("product-plus"), 2)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.adapter.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: EventID("success-first-event"), OrderID: order.ID, FinalizedAt: f.now.Add(time.Minute),
	}); err != nil {
		t.Fatal(err)
	}
	before := f.cdks.availableCount(SourcePlus)
	_, err = f.adapter.FinalPaymentExpired(context.Background(), FinalPaymentExpired{
		EventID: EventID("expiry-after-success"), OrderID: order.ID, FinalizedAt: order.ExpiresAt,
	})
	if !errors.Is(err, ErrFinalStateConflict) || f.cdks.availableCount(SourcePlus) != before {
		t.Fatalf("error=%v available=%d want=%d", err, f.cdks.availableCount(SourcePlus), before)
	}
}

func TestConcurrentDuplicateSuccessIssuesOneBatch(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("concurrent-success"), ProductID("product-plus"), 3)
	if err != nil {
		t.Fatal(err)
	}
	event := FinalPaymentSucceeded{EventID: EventID("concurrent-success-event"), OrderID: order.ID, FinalizedAt: f.now.Add(time.Minute)}
	results := make(chan StoreOrder, 2)
	errorsCh := make(chan error, 2)
	var wait sync.WaitGroup
	for range 2 {
		wait.Add(1)
		go func() {
			defer wait.Done()
			result, err := f.adapter.FinalPaymentSucceeded(context.Background(), event)
			results <- result
			errorsCh <- err
		}()
	}
	wait.Wait()
	close(results)
	close(errorsCh)
	for err := range errorsCh {
		if err != nil {
			t.Fatalf("concurrent success failed: %v", err)
		}
	}
	var first []CDKRef
	for result := range results {
		if first == nil {
			first = result.IssuedBatch.CDKRefs
		} else if !sameCDKRefs(first, result.IssuedBatch.CDKRefs) {
			t.Fatalf("concurrent results differ: %q vs %q", first, result.IssuedBatch.CDKRefs)
		}
	}
	if stats := f.cdks.snapshotStats(); stats.IssueTransitions != 1 {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestGlobalFinalEventIDCannotBeReusedForAnotherOrder(t *testing.T) {
	f := newFixture()
	first, _ := f.create(OrderID("event-order-a"), ProductID("product-plus"), 1)
	second, _ := f.create(OrderID("event-order-b"), ProductID("product-plus"), 1)
	eventID := EventID("global-event")
	if _, err := f.adapter.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: eventID, OrderID: first.ID, FinalizedAt: f.now.Add(time.Minute),
	}); err != nil {
		t.Fatal(err)
	}
	_, err := f.adapter.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: eventID, OrderID: second.ID, FinalizedAt: f.now.Add(time.Minute),
	})
	if !errors.Is(err, ErrIdempotencyConflict) {
		t.Fatalf("reused event error=%v, want %v", err, ErrIdempotencyConflict)
	}
}

func TestProductSnapshotAndAuthorizationBoundaryRemainStable(t *testing.T) {
	f := newFixture()
	order, err := f.create(OrderID("snapshot-order"), ProductID("product-pro-5x"), 2)
	if err != nil {
		t.Fatal(err)
	}
	original := order.Product
	updated := f.products.get(order.Product.ID)
	updated.Title = "Changed later"
	updated.Status = ProductOffShelf
	f.products.set(updated)
	if _, err := f.adapter.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: EventID("snapshot-success"), OrderID: order.ID, FinalizedAt: f.now.Add(time.Minute),
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := f.service.ViewIssuedOrder(context.Background(), ViewIssuedOrderRequest{OrderID: order.ID}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("missing authorization error=%v", err)
	}
	view, err := f.service.ViewIssuedOrder(context.Background(), ViewIssuedOrderRequest{
		OrderID: order.ID, AuthorizationDecisionRef: AuthorizationDecisionRef("synthetic-allow"),
	})
	if err != nil || view.Product != original {
		t.Fatalf("view=%#v err=%v want product=%#v", view, err, original)
	}
	joined := strings.Join(view.CDKsForCustomer(), "|")
	if strings.Contains(view.String(), joined) || strings.Contains(view.GoString(), joined) || !strings.Contains(view.String(), redactedCDK) {
		t.Fatalf("customer view formatting leaked plaintext: %s", view.String())
	}
}

func TestOffShelfAndMappingFailuresStopBeforeReservation(t *testing.T) {
	f := newFixture()
	product := f.products.get(ProductID("product-plus"))
	product.Status = ProductOffShelf
	f.products.set(product)
	if _, err := f.create(OrderID("off-shelf"), product.ID, 2); !errors.Is(err, ErrProductOffShelf) {
		t.Fatalf("off-shelf error=%v", err)
	}
	product.Status = ProductOnShelf
	product.SourceID = SourcePro5x
	f.products.set(product)
	if _, err := f.create(OrderID("mapping-error"), product.ID, 2); !errors.Is(err, ErrMappingMismatch) {
		t.Fatalf("mapping error=%v", err)
	}
	if stats := f.cdks.snapshotStats(); stats.ReserveCalls != 0 {
		t.Fatalf("invalid product reached 01: %#v", stats)
	}
}

func assertUniqueRefs(t *testing.T, refs []CDKRef, want int) {
	t.Helper()
	if len(refs) != want {
		t.Fatalf("refs=%q length=%d want=%d", refs, len(refs), want)
	}
	seen := make(map[CDKRef]struct{}, len(refs))
	for _, ref := range refs {
		if ref == "" {
			t.Fatal("empty CDK ref")
		}
		if _, exists := seen[ref]; exists {
			t.Fatalf("duplicate CDK ref %q", ref)
		}
		seen[ref] = struct{}{}
	}
}
