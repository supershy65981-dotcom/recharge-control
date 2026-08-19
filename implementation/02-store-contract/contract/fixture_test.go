package contract

import (
	"context"
	"fmt"
	"sync"
	"time"
)

type fixtureProducts struct {
	mu    sync.RWMutex
	items map[ProductID]ProductSnapshot
}

func (f *fixtureProducts) Snapshot(_ context.Context, productID ProductID) (ProductSnapshot, error) {
	f.mu.RLock()
	defer f.mu.RUnlock()
	product, ok := f.items[productID]
	if !ok {
		return ProductSnapshot{}, ErrUnknownProduct
	}
	return product, nil
}

func (f *fixtureProducts) get(productID ProductID) ProductSnapshot {
	f.mu.RLock()
	defer f.mu.RUnlock()
	return f.items[productID]
}

func (f *fixtureProducts) set(product ProductSnapshot) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.items[product.ID] = product
}

type fixtureOrders struct {
	mu                                sync.Mutex
	items                             map[OrderID]StoreOrder
	events                            map[EventID]FinalEventRecord
	failBeginCreateAfterPersistOnce   bool
	failMarkSoldOutBeforePersistOnce  bool
	failMarkSoldOutAfterPersistOnce   bool
	failMarkReservedAfterPersistOnce  bool
	failMarkIssuedAfterPersistOnce    bool
	failMarkReleasedBeforePersistOnce bool
	failMarkReleasedAfterPersistOnce  bool
}

func newFixtureOrders() *fixtureOrders {
	return &fixtureOrders{
		items:  make(map[OrderID]StoreOrder),
		events: make(map[EventID]FinalEventRecord),
	}
}

func (f *fixtureOrders) Get(_ context.Context, orderID OrderID) (StoreOrder, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	order, ok := f.items[orderID]
	if !ok {
		return StoreOrder{}, ErrOrderNotFound
	}
	return cloneOrder(order), nil
}

func (f *fixtureOrders) BeginCreate(_ context.Context, order StoreOrder) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if current, ok := f.items[order.ID]; ok {
		if current.Product.ID == order.Product.ID && current.Quantity == order.Quantity && current.CreatedAt.Equal(order.CreatedAt) && current.ExpiresAt.Equal(order.ExpiresAt) {
			return nil
		}
		return ErrIdempotencyConflict
	}
	if order.State != OrderLocking || order.Quantity <= 0 {
		return ErrStateConflict
	}
	f.items[order.ID] = cloneOrder(order)
	if f.failBeginCreateAfterPersistOnce {
		f.failBeginCreateAfterPersistOnce = false
		return fmt.Errorf("synthetic uncertain create intent write")
	}
	return nil
}

func (f *fixtureOrders) MarkCreateSoldOut(_ context.Context, orderID OrderID) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failMarkSoldOutBeforePersistOnce {
		f.failMarkSoldOutBeforePersistOnce = false
		return fmt.Errorf("synthetic unavailable sold-out write")
	}
	order, ok := f.items[orderID]
	if !ok {
		return ErrOrderNotFound
	}
	if order.State == OrderSoldOut {
		return nil
	}
	if order.State != OrderLocking || order.Lock.BatchRef != "" {
		return ErrStateConflict
	}
	order.State = OrderSoldOut
	f.items[orderID] = cloneOrder(order)
	if f.failMarkSoldOutAfterPersistOnce {
		f.failMarkSoldOutAfterPersistOnce = false
		return fmt.Errorf("synthetic uncertain sold-out write")
	}
	return nil
}

func (f *fixtureOrders) MarkReserved(_ context.Context, orderID OrderID, lock LockReceipt) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	order, ok := f.items[orderID]
	if !ok {
		return ErrOrderNotFound
	}
	if order.State == OrderAwaitingFinalPayment && sameLock(order.Lock, lock) {
		return nil
	}
	if order.State != OrderLocking {
		return ErrStateConflict
	}
	order.Lock = cloneLock(lock)
	order.State = OrderAwaitingFinalPayment
	f.items[orderID] = cloneOrder(order)
	if f.failMarkReservedAfterPersistOnce {
		f.failMarkReservedAfterPersistOnce = false
		return fmt.Errorf("synthetic uncertain reserved write")
	}
	return nil
}

func (f *fixtureOrders) ClaimFinalEvent(_ context.Context, event FinalEventRecord) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if existing, ok := f.events[event.EventID]; ok {
		if existing.OrderID == event.OrderID && existing.Kind == event.Kind && existing.FinalizedAt.Equal(event.FinalizedAt) {
			return nil
		}
		return ErrIdempotencyConflict
	}
	f.events[event.EventID] = event
	return nil
}

func (f *fixtureOrders) MarkIssued(_ context.Context, orderID OrderID, eventID EventID, issued IssueReceipt, finalizedAt time.Time) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	order, ok := f.items[orderID]
	if !ok {
		return ErrOrderNotFound
	}
	if order.State == OrderIssued && sameIssue(order.IssuedBatch, issued) {
		return nil
	}
	if order.State != OrderAwaitingFinalPayment && order.State != OrderReleased {
		return ErrStateConflict
	}
	order.State = OrderIssued
	order.FinalEventID = eventID
	order.FinalizedAt = finalizedAt
	order.IssuedBatch = cloneIssue(issued)
	f.items[orderID] = cloneOrder(order)
	if f.failMarkIssuedAfterPersistOnce {
		f.failMarkIssuedAfterPersistOnce = false
		return fmt.Errorf("synthetic uncertain issued write")
	}
	return nil
}

func (f *fixtureOrders) MarkReleased(_ context.Context, orderID OrderID, eventID EventID, finalizedAt time.Time) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failMarkReleasedBeforePersistOnce {
		f.failMarkReleasedBeforePersistOnce = false
		return fmt.Errorf("synthetic unavailable released write")
	}
	order, ok := f.items[orderID]
	if !ok {
		return ErrOrderNotFound
	}
	if order.State == OrderReleased && order.ReleasedEventID == eventID && order.ReleasedAt.Equal(finalizedAt) {
		return nil
	}
	if order.State != OrderAwaitingFinalPayment {
		return ErrStateConflict
	}
	order.State = OrderReleased
	order.FinalEventID = eventID
	order.FinalizedAt = finalizedAt
	order.ReleasedEventID = eventID
	order.ReleasedAt = finalizedAt
	f.items[orderID] = cloneOrder(order)
	if f.failMarkReleasedAfterPersistOnce {
		f.failMarkReleasedAfterPersistOnce = false
		return fmt.Errorf("synthetic uncertain released write")
	}
	return nil
}

func (f *fixtureOrders) setFailBeginCreateAfterPersistOnce() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.failBeginCreateAfterPersistOnce = true
}

func (f *fixtureOrders) setFailMarkSoldOutBeforePersistOnce() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.failMarkSoldOutBeforePersistOnce = true
}

func (f *fixtureOrders) setFailMarkSoldOutAfterPersistOnce() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.failMarkSoldOutAfterPersistOnce = true
}

func (f *fixtureOrders) setFailMarkReservedAfterPersistOnce() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.failMarkReservedAfterPersistOnce = true
}

func (f *fixtureOrders) setFailMarkIssuedAfterPersistOnce() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.failMarkIssuedAfterPersistOnce = true
}

func (f *fixtureOrders) setFailMarkReleasedBeforePersistOnce() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.failMarkReleasedBeforePersistOnce = true
}

func (f *fixtureOrders) setFailMarkReleasedAfterPersistOnce() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.failMarkReleasedAfterPersistOnce = true
}

func (f *fixtureOrders) eventCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.events)
}

type fixtureCDKStats struct {
	ReserveCalls       int
	ReserveTransitions int
	IssueReservedCalls int
	AcquireIssueCalls  int
	IssueTransitions   int
	ReleaseCalls       int
	ReleaseTransitions int
	RevealCalls        int
}

type fixtureIssueRecord struct {
	mode            string
	reservedRequest IssueReservedBatchRequest
	acquireRequest  AcquireAndIssueBatchRequest
	receipt         IssueReceipt
}

type fixtureCDKs struct {
	mu                sync.Mutex
	available         map[CDKSourceID]int64
	reserveRequests   map[OrderID]ReserveBatchRequest
	locks             map[OrderID]LockReceipt
	issued            map[OrderID]fixtureIssueRecord
	released          map[OrderID]ReleaseBatchRequest
	secrets           map[CDKRef]SecretCDK
	stats             fixtureCDKStats
	inventoryOverride *InventorySnapshot
	inventoryErr      error
	reserveErr        error
	issueErr          error
	releaseErr        error
	revealErr         error
}

func newFixtureCDKs() *fixtureCDKs {
	return &fixtureCDKs{
		available:       make(map[CDKSourceID]int64),
		reserveRequests: make(map[OrderID]ReserveBatchRequest),
		locks:           make(map[OrderID]LockReceipt),
		issued:          make(map[OrderID]fixtureIssueRecord),
		released:        make(map[OrderID]ReleaseBatchRequest),
		secrets:         make(map[CDKRef]SecretCDK),
	}
}

func (f *fixtureCDKs) Inventory(_ context.Context, sourceID CDKSourceID) (InventorySnapshot, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.inventoryErr != nil {
		return InventorySnapshot{}, f.inventoryErr
	}
	if f.inventoryOverride != nil {
		return *f.inventoryOverride, nil
	}
	return InventorySnapshot{
		Category:               categoryForSource(sourceID),
		SourceID:               sourceID,
		ValidAvailableUnlocked: f.available[sourceID],
		ObservedAt:             time.Unix(1_786_121_600, 0).UTC(),
		Version:                "fixture-v2",
	}, nil
}

func (f *fixtureCDKs) ReserveBatch(_ context.Context, request ReserveBatchRequest) (LockReceipt, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.stats.ReserveCalls++
	if f.reserveErr != nil {
		return LockReceipt{}, f.reserveErr
	}
	if request.OrderID == "" || request.Quantity <= 0 || request.Category == "" || request.SourceID == "" || request.ExpiresAt.IsZero() {
		return LockReceipt{}, ErrInvalidInput
	}
	if existing, ok := f.locks[request.OrderID]; ok {
		if !sameReserveRequest(f.reserveRequests[request.OrderID], request) {
			return LockReceipt{}, ErrIdempotencyConflict
		}
		return cloneLock(existing), nil
	}
	if f.available[request.SourceID] < int64(request.Quantity) {
		return LockReceipt{}, ErrNoInventory
	}
	f.available[request.SourceID] -= int64(request.Quantity)
	f.stats.ReserveTransitions++
	refs := f.allocate(request.OrderID, request.SourceID, 1, request.Quantity)
	lock := LockReceipt{
		OrderID:    request.OrderID,
		BatchRef:   BatchRef("batch-" + string(request.OrderID) + "-1"),
		Generation: 1,
		CDKRefs:    refs,
		Category:   request.Category,
		SourceID:   request.SourceID,
		Quantity:   request.Quantity,
		ExpiresAt:  request.ExpiresAt,
	}
	f.reserveRequests[request.OrderID] = request
	f.locks[request.OrderID] = cloneLock(lock)
	return cloneLock(lock), nil
}

func (f *fixtureCDKs) IssueReservedBatch(_ context.Context, request IssueReservedBatchRequest) (IssueReceipt, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.stats.IssueReservedCalls++
	if f.issueErr != nil {
		return IssueReceipt{}, f.issueErr
	}
	if _, ok := f.released[request.OrderID]; ok {
		return IssueReceipt{}, ErrReservationReleased
	}
	if existing, ok := f.issued[request.OrderID]; ok {
		if existing.mode != "reserved" || !sameIssueReservedRequest(existing.reservedRequest, request) {
			return IssueReceipt{}, ErrIdempotencyConflict
		}
		return cloneIssue(existing.receipt), nil
	}
	lock, ok := f.locks[request.OrderID]
	if !ok || request.RegistrationNote != StoreFulfillmentNote || lock.BatchRef != request.BatchRef || lock.Generation != request.Generation || !sameCDKRefs(lock.CDKRefs, request.ExpectedCDKRefs) {
		return IssueReceipt{}, ErrStateConflict
	}
	f.stats.IssueTransitions++
	receipt := IssueReceipt{
		OrderID:          request.OrderID,
		BatchRef:         lock.BatchRef,
		Generation:       lock.Generation,
		CDKRefs:          copyCDKRefs(lock.CDKRefs),
		Category:         lock.Category,
		SourceID:         lock.SourceID,
		Quantity:         lock.Quantity,
		RegistrationNote: request.RegistrationNote,
	}
	f.issued[request.OrderID] = fixtureIssueRecord{mode: "reserved", reservedRequest: cloneIssueReservedRequest(request), receipt: cloneIssue(receipt)}
	return cloneIssue(receipt), nil
}

func (f *fixtureCDKs) AcquireAndIssueBatch(_ context.Context, request AcquireAndIssueBatchRequest) (IssueReceipt, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.stats.AcquireIssueCalls++
	if f.issueErr != nil {
		return IssueReceipt{}, f.issueErr
	}
	if existing, ok := f.issued[request.OrderID]; ok {
		if existing.mode != "acquire" || !sameAcquireRequest(existing.acquireRequest, request) {
			return IssueReceipt{}, ErrIdempotencyConflict
		}
		return cloneIssue(existing.receipt), nil
	}
	lock, locked := f.locks[request.OrderID]
	if !locked {
		return IssueReceipt{}, ErrStateConflict
	}
	if _, released := f.released[request.OrderID]; !released {
		return IssueReceipt{}, ErrStateConflict
	}
	if request.Quantity <= 0 || request.Category != lock.Category || request.SourceID != lock.SourceID || request.RegistrationNote != StoreFulfillmentNote {
		return IssueReceipt{}, ErrStateConflict
	}
	if f.available[request.SourceID] < int64(request.Quantity) {
		return IssueReceipt{}, ErrNoInventory
	}
	generation := lock.Generation + 1
	f.available[request.SourceID] -= int64(request.Quantity)
	f.stats.IssueTransitions++
	refs := f.allocate(request.OrderID, request.SourceID, generation, request.Quantity)
	receipt := IssueReceipt{
		OrderID:          request.OrderID,
		BatchRef:         BatchRef(fmt.Sprintf("batch-%s-%d", request.OrderID, generation)),
		Generation:       generation,
		CDKRefs:          refs,
		Category:         request.Category,
		SourceID:         request.SourceID,
		Quantity:         request.Quantity,
		RegistrationNote: request.RegistrationNote,
	}
	f.issued[request.OrderID] = fixtureIssueRecord{mode: "acquire", acquireRequest: request, receipt: cloneIssue(receipt)}
	return cloneIssue(receipt), nil
}

func (f *fixtureCDKs) ReleaseBatch(_ context.Context, request ReleaseBatchRequest) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.stats.ReleaseCalls++
	if f.releaseErr != nil {
		return f.releaseErr
	}
	if _, ok := f.issued[request.OrderID]; ok {
		return ErrStateConflict
	}
	if existing, ok := f.released[request.OrderID]; ok {
		if !sameReleaseRequest(existing, request) {
			return ErrIdempotencyConflict
		}
		return nil
	}
	lock, ok := f.locks[request.OrderID]
	if !ok || lock.BatchRef != request.BatchRef || lock.Generation != request.Generation || !sameCDKRefs(lock.CDKRefs, request.ExpectedCDKRefs) {
		return ErrStateConflict
	}
	f.released[request.OrderID] = cloneReleaseRequest(request)
	f.stats.ReleaseTransitions++
	f.available[lock.SourceID] += int64(lock.Quantity)
	return nil
}

func (f *fixtureCDKs) RevealIssuedBatch(_ context.Context, request RevealIssuedBatchRequest) (RevealedBatch, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.stats.RevealCalls++
	if f.revealErr != nil {
		return RevealedBatch{}, f.revealErr
	}
	issued, ok := f.issued[request.OrderID]
	if !ok || issued.receipt.BatchRef != request.BatchRef || issued.receipt.Generation != request.Generation || !sameCDKRefs(issued.receipt.CDKRefs, request.CDKRefs) {
		return RevealedBatch{}, ErrCDKNotIssued
	}
	cdks := make([]SecretCDK, len(request.CDKRefs))
	for index, ref := range request.CDKRefs {
		cdks[index] = f.secrets[ref]
	}
	return RevealedBatch{
		OrderID:    request.OrderID,
		BatchRef:   request.BatchRef,
		Generation: request.Generation,
		CDKRefs:    copyCDKRefs(request.CDKRefs),
		CDKs:       copySecretCDKs(cdks),
	}, nil
}

func (f *fixtureCDKs) allocate(orderID OrderID, sourceID CDKSourceID, generation, quantity int) []CDKRef {
	refs := make([]CDKRef, quantity)
	for index := range refs {
		ref := CDKRef(fmt.Sprintf("cdk-ref-%s-%d-%d", orderID, generation, index+1))
		secret, _ := NewSecretCDK(fmt.Sprintf("AbC-%s-%s-%d-%d", sourceID, orderID, generation, index+1))
		refs[index] = ref
		f.secrets[ref] = secret
	}
	return refs
}

func (f *fixtureCDKs) setAvailable(sourceID CDKSourceID, count int64) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.available[sourceID] = count
}

func (f *fixtureCDKs) setInventoryOverride(snapshot InventorySnapshot) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.inventoryOverride = &snapshot
}

func (f *fixtureCDKs) availableCount(sourceID CDKSourceID) int64 {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.available[sourceID]
}

func (f *fixtureCDKs) snapshotStats() fixtureCDKStats {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.stats
}

func (f *fixtureCDKs) setRevealError(err error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.revealErr = err
}

func sameReserveRequest(left, right ReserveBatchRequest) bool {
	return left.OrderID == right.OrderID && left.Category == right.Category && left.SourceID == right.SourceID && left.Quantity == right.Quantity && left.ExpiresAt.Equal(right.ExpiresAt)
}

func sameIssueReservedRequest(left, right IssueReservedBatchRequest) bool {
	return left.OrderID == right.OrderID && left.EventID == right.EventID && left.BatchRef == right.BatchRef && left.Generation == right.Generation && left.RegistrationNote == right.RegistrationNote && left.FinalizedAt.Equal(right.FinalizedAt) && sameCDKRefs(left.ExpectedCDKRefs, right.ExpectedCDKRefs)
}

func sameAcquireRequest(left, right AcquireAndIssueBatchRequest) bool {
	return left.OrderID == right.OrderID && left.EventID == right.EventID && left.Category == right.Category && left.SourceID == right.SourceID && left.Quantity == right.Quantity && left.RegistrationNote == right.RegistrationNote && left.FinalizedAt.Equal(right.FinalizedAt)
}

func sameReleaseRequest(left, right ReleaseBatchRequest) bool {
	return left.OrderID == right.OrderID && left.EventID == right.EventID && left.BatchRef == right.BatchRef && left.Generation == right.Generation && left.FinalizedAt.Equal(right.FinalizedAt) && sameCDKRefs(left.ExpectedCDKRefs, right.ExpectedCDKRefs)
}

func cloneIssueReservedRequest(request IssueReservedBatchRequest) IssueReservedBatchRequest {
	request.ExpectedCDKRefs = copyCDKRefs(request.ExpectedCDKRefs)
	return request
}

func cloneReleaseRequest(request ReleaseBatchRequest) ReleaseBatchRequest {
	request.ExpectedCDKRefs = copyCDKRefs(request.ExpectedCDKRefs)
	return request
}

func categoryForSource(sourceID CDKSourceID) CDKCategory {
	switch sourceID {
	case SourcePlus:
		return CategoryPlus
	case SourcePro5x:
		return CategoryPro5x
	case SourcePro20x:
		return CategoryPro20x
	default:
		return ""
	}
}

type fixture struct {
	service  *Service
	adapter  *FinalPaymentAdapter
	facts    *ConsoleFactAdapter
	catalog  *FixedCatalog
	products *fixtureProducts
	cdks     *fixtureCDKs
	orders   *fixtureOrders
	now      time.Time
}

func newFixture() *fixture {
	catalog, err := NewFixedCatalog(FixedProductIDs{
		Plus: ProductID("product-plus"), Pro5x: ProductID("product-pro-5x"), Pro20x: ProductID("product-pro-20x"),
	})
	if err != nil {
		panic(err)
	}
	products := &fixtureProducts{items: map[ProductID]ProductSnapshot{
		ProductID("product-plus"): {
			ID: ProductID("product-plus"), Title: "Plus", Details: "Synthetic fixture",
			Price: Money{Currency: "USD", MinorUnits: 999}, Status: ProductOnShelf, Sort: 1,
			Category: CategoryPlus, SourceID: SourcePlus,
		},
		ProductID("product-pro-5x"): {
			ID: ProductID("product-pro-5x"), Title: "Pro 5x", Details: "Synthetic fixture",
			Price: Money{Currency: "USD", MinorUnits: 1_999}, Status: ProductOnShelf, Sort: 2,
			Category: CategoryPro5x, SourceID: SourcePro5x,
		},
		ProductID("product-pro-20x"): {
			ID: ProductID("product-pro-20x"), Title: "Pro 20x", Details: "Synthetic fixture",
			Price: Money{Currency: "USD", MinorUnits: 4_999}, Status: ProductOnShelf, Sort: 3,
			Category: CategoryPro20x, SourceID: SourcePro20x,
		},
	}}
	cdks := newFixtureCDKs()
	cdks.setAvailable(SourcePlus, 8)
	cdks.setAvailable(SourcePro5x, 8)
	cdks.setAvailable(SourcePro20x, 8)
	orders := newFixtureOrders()
	service, err := NewService(catalog, products, cdks, orders)
	if err != nil {
		panic(err)
	}
	adapter, err := NewFinalPaymentAdapter(service)
	if err != nil {
		panic(err)
	}
	facts, err := NewConsoleFactAdapter(service)
	if err != nil {
		panic(err)
	}
	return &fixture{
		service: service, adapter: adapter, facts: facts, catalog: catalog,
		products: products, cdks: cdks, orders: orders,
		now: time.Unix(1_786_121_600, 0).UTC(),
	}
}

func (f *fixture) create(orderID OrderID, productID ProductID, quantity int) (StoreOrder, error) {
	return f.service.CreateOrder(context.Background(), CreateOrderCommand{
		OrderID: orderID, ProductID: productID, Quantity: quantity, CreatedAt: f.now,
	})
}
