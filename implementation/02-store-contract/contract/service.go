package contract

import (
	"context"
	"errors"
	"fmt"
	"time"
)

type Service struct {
	catalog  *FixedCatalog
	products ProductReader
	cdks     CDKResourcePort
	orders   StoreOrderRepository
}

func NewService(catalog *FixedCatalog, products ProductReader, cdks CDKResourcePort, orders StoreOrderRepository) (*Service, error) {
	if catalog == nil || products == nil || cdks == nil || orders == nil {
		return nil, fmt.Errorf("%w: required dependency is nil", ErrInvalidInput)
	}
	return &Service{catalog: catalog, products: products, cdks: cdks, orders: orders}, nil
}

func (s *Service) Inventory(ctx context.Context, productID ProductID) (InventorySnapshot, error) {
	binding, err := s.catalog.Resolve(productID)
	if err != nil {
		return InventorySnapshot{}, err
	}
	snapshot, err := s.cdks.Inventory(ctx, binding.SourceID)
	if err != nil {
		return InventorySnapshot{}, fmt.Errorf("read 01 inventory: %w", ErrResourceOperation)
	}
	if snapshot.SourceID != binding.SourceID || snapshot.Category != binding.Category || snapshot.ValidAvailableUnlocked < 0 || snapshot.ObservedAt.IsZero() {
		return InventorySnapshot{}, fmt.Errorf("%w: invalid 01 inventory snapshot", ErrMappingMismatch)
	}
	return snapshot, nil
}

// InventoryForQuantity projects whether the current derived inventory can
// satisfy one all-or-nothing order. ReserveBatch remains the atomic authority.
func (s *Service) InventoryForQuantity(ctx context.Context, productID ProductID, quantity int) (QuantityInventory, error) {
	if quantity <= 0 {
		return QuantityInventory{}, fmt.Errorf("%w: quantity must be positive", ErrInvalidInput)
	}
	snapshot, err := s.Inventory(ctx, productID)
	if err != nil {
		return QuantityInventory{}, err
	}
	return QuantityInventory{
		ProductID:              productID,
		Category:               snapshot.Category,
		SourceID:               snapshot.SourceID,
		RequestedQuantity:      quantity,
		ValidAvailableUnlocked: snapshot.ValidAvailableUnlocked,
		CanReserve:             snapshot.ValidAvailableUnlocked >= int64(quantity),
		ObservedAt:             snapshot.ObservedAt,
		Version:                snapshot.Version,
	}, nil
}

func (s *Service) CreateOrder(ctx context.Context, command CreateOrderCommand) (StoreOrder, error) {
	command, err := canonicalCreateCommand(command)
	if err != nil {
		return StoreOrder{}, err
	}

	if existing, getErr := s.getOrder(ctx, command.OrderID); getErr == nil {
		return s.resumeCreate(ctx, existing, command)
	} else if !errors.Is(getErr, ErrOrderNotFound) {
		return StoreOrder{}, getErr
	}

	binding, err := s.catalog.Resolve(command.ProductID)
	if err != nil {
		return StoreOrder{}, err
	}
	product, err := s.products.Snapshot(ctx, command.ProductID)
	if err != nil {
		if errors.Is(err, ErrUnknownProduct) {
			return StoreOrder{}, ErrUnknownProduct
		}
		return StoreOrder{}, fmt.Errorf("read product snapshot: %w", ErrProductRead)
	}
	if err := validateSnapshotMapping(product, binding); err != nil {
		return StoreOrder{}, err
	}
	if product.Status != ProductOnShelf {
		return StoreOrder{}, ErrProductOffShelf
	}

	intent := StoreOrder{
		ID:        command.OrderID,
		Product:   product,
		Quantity:  command.Quantity,
		State:     OrderLocking,
		CreatedAt: command.CreatedAt,
		ExpiresAt: command.ExpiresAt,
	}
	if err := s.orders.BeginCreate(ctx, cloneOrder(intent)); err != nil {
		existing, getErr := s.getOrder(ctx, command.OrderID)
		if getErr != nil {
			return StoreOrder{}, fmt.Errorf("persist create intent: %w", ErrPersistence)
		}
		return s.resumeCreate(ctx, existing, command)
	}
	return s.resumeCreate(ctx, intent, command)
}

func (s *Service) resumeCreate(ctx context.Context, order StoreOrder, command CreateOrderCommand) (StoreOrder, error) {
	if err := validateCreateFingerprint(order, command); err != nil {
		return StoreOrder{}, err
	}
	if order.State == OrderSoldOut {
		return StoreOrder{}, ErrSoldOut
	}
	if order.State != OrderLocking {
		return cloneOrder(order), nil
	}

	binding, err := s.catalog.Resolve(order.Product.ID)
	if err != nil {
		return StoreOrder{}, err
	}
	if err := validateSnapshotMapping(order.Product, binding); err != nil {
		return StoreOrder{}, err
	}
	lock, err := s.cdks.ReserveBatch(ctx, ReserveBatchRequest{
		OrderID:   order.ID,
		Category:  binding.Category,
		SourceID:  binding.SourceID,
		Quantity:  order.Quantity,
		ExpiresAt: order.ExpiresAt,
	})
	if err != nil {
		if errors.Is(err, ErrNoInventory) {
			if soldOutErr := s.orders.MarkCreateSoldOut(ctx, order.ID); soldOutErr != nil {
				current, getErr := s.getOrder(ctx, order.ID)
				if getErr == nil {
					if fingerprintErr := validateCreateFingerprint(current, command); fingerprintErr != nil {
						return StoreOrder{}, fingerprintErr
					}
					switch current.State {
					case OrderSoldOut:
						return StoreOrder{}, ErrSoldOut
					case OrderAwaitingFinalPayment, OrderReleased, OrderIssued:
						return cloneOrder(current), nil
					}
				}
				return StoreOrder{}, fmt.Errorf("persist sold-out create result: %w", ErrPersistence)
			}
			return StoreOrder{}, ErrSoldOut
		}
		if errors.Is(err, ErrIdempotencyConflict) {
			return StoreOrder{}, ErrIdempotencyConflict
		}
		return StoreOrder{}, fmt.Errorf("reserve CDK batch: %w", ErrResourceOperation)
	}
	if err := validateLock(lock, order, binding); err != nil {
		return StoreOrder{}, err
	}

	if err := s.orders.MarkReserved(ctx, order.ID, cloneLock(lock)); err != nil {
		current, getErr := s.getOrder(ctx, order.ID)
		if getErr == nil && current.State != OrderLocking && sameLock(current.Lock, lock) {
			return current, nil
		}
		return StoreOrder{}, fmt.Errorf("persist reserved order: %w", ErrPersistence)
	}
	current, err := s.getOrder(ctx, order.ID)
	if err != nil {
		return StoreOrder{}, fmt.Errorf("reload reserved order: %w", ErrPersistence)
	}
	if current.State == OrderLocking || !sameLock(current.Lock, lock) {
		return StoreOrder{}, fmt.Errorf("reload reserved order: %w", ErrStateConflict)
	}
	return current, nil
}

func (s *Service) ApplyFinalPaymentSucceeded(ctx context.Context, event FinalPaymentSucceeded) (StoreOrder, error) {
	if err := validateFinalEvent(event.EventID, event.OrderID, event.FinalizedAt); err != nil {
		return StoreOrder{}, err
	}
	order, err := s.getOrder(ctx, event.OrderID)
	if err != nil {
		return StoreOrder{}, err
	}
	if order.State == OrderSoldOut {
		return StoreOrder{}, fmt.Errorf("%w: sold-out order has no reservation", ErrStateConflict)
	}
	if err := s.claimFinalEvent(ctx, FinalEventRecord{
		EventID: event.EventID, OrderID: event.OrderID, Kind: FinalEventSucceeded, FinalizedAt: event.FinalizedAt,
	}); err != nil {
		return StoreOrder{}, err
	}

	var issued IssueReceipt
	reacquired := false
	switch order.State {
	case OrderIssued:
		return order, nil
	case OrderAwaitingFinalPayment:
		issued, err = s.cdks.IssueReservedBatch(ctx, IssueReservedBatchRequest{
			OrderID:          order.ID,
			EventID:          event.EventID,
			BatchRef:         order.Lock.BatchRef,
			Generation:       order.Lock.Generation,
			ExpectedCDKRefs:  copyCDKRefs(order.Lock.CDKRefs),
			RegistrationNote: StoreFulfillmentNote,
			FinalizedAt:      event.FinalizedAt,
		})
		if errors.Is(err, ErrReservationReleased) {
			reacquired = true
			issued, err = s.cdks.AcquireAndIssueBatch(ctx, AcquireAndIssueBatchRequest{
				OrderID:          order.ID,
				EventID:          event.EventID,
				Category:         order.Product.Category,
				SourceID:         order.Product.SourceID,
				Quantity:         order.Quantity,
				RegistrationNote: StoreFulfillmentNote,
				FinalizedAt:      event.FinalizedAt,
			})
			if errors.Is(err, ErrNoInventory) {
				return StoreOrder{}, ErrReacquireUnavailable
			}
		}
	case OrderReleased:
		reacquired = true
		issued, err = s.cdks.AcquireAndIssueBatch(ctx, AcquireAndIssueBatchRequest{
			OrderID:          order.ID,
			EventID:          event.EventID,
			Category:         order.Product.Category,
			SourceID:         order.Product.SourceID,
			Quantity:         order.Quantity,
			RegistrationNote: StoreFulfillmentNote,
			FinalizedAt:      event.FinalizedAt,
		})
		if errors.Is(err, ErrNoInventory) {
			return StoreOrder{}, ErrReacquireUnavailable
		}
	default:
		return StoreOrder{}, fmt.Errorf("%w: order is not ready for a final success", ErrStateConflict)
	}
	if err != nil {
		if errors.Is(err, ErrStateConflict) {
			return StoreOrder{}, ErrFinalStateConflict
		}
		if errors.Is(err, ErrIdempotencyConflict) {
			return StoreOrder{}, ErrIdempotencyConflict
		}
		return StoreOrder{}, fmt.Errorf("issue CDK batch: %w", ErrResourceOperation)
	}
	if err := validateIssue(issued, order, reacquired); err != nil {
		return StoreOrder{}, err
	}

	if err := s.orders.MarkIssued(ctx, order.ID, event.EventID, cloneIssue(issued), event.FinalizedAt); err != nil {
		return s.resolveSucceededWrite(ctx, order.ID, issued)
	}
	return s.resolveSucceededWrite(ctx, order.ID, issued)
}

func (s *Service) ApplyFinalPaymentExpired(ctx context.Context, event FinalPaymentExpired) (StoreOrder, error) {
	if err := validateFinalEvent(event.EventID, event.OrderID, event.FinalizedAt); err != nil {
		return StoreOrder{}, err
	}
	order, err := s.getOrder(ctx, event.OrderID)
	if err != nil {
		return StoreOrder{}, err
	}
	if order.State == OrderSoldOut {
		return StoreOrder{}, fmt.Errorf("%w: sold-out order has no reservation", ErrStateConflict)
	}
	if event.FinalizedAt.Before(order.ExpiresAt) {
		return StoreOrder{}, ErrPrematureRelease
	}
	if err := s.claimFinalEvent(ctx, FinalEventRecord{
		EventID: event.EventID, OrderID: event.OrderID, Kind: FinalEventExpired, FinalizedAt: event.FinalizedAt,
	}); err != nil {
		return StoreOrder{}, err
	}
	switch order.State {
	case OrderReleased:
		return order, nil
	case OrderIssued:
		return StoreOrder{}, ErrFinalStateConflict
	case OrderAwaitingFinalPayment:
	default:
		return StoreOrder{}, fmt.Errorf("%w: order is not ready for a release fact", ErrStateConflict)
	}

	err = s.cdks.ReleaseBatch(ctx, ReleaseBatchRequest{
		OrderID:         order.ID,
		EventID:         event.EventID,
		BatchRef:        order.Lock.BatchRef,
		Generation:      order.Lock.Generation,
		ExpectedCDKRefs: copyCDKRefs(order.Lock.CDKRefs),
		FinalizedAt:     event.FinalizedAt,
	})
	if err != nil {
		if errors.Is(err, ErrStateConflict) {
			return StoreOrder{}, ErrFinalStateConflict
		}
		if errors.Is(err, ErrIdempotencyConflict) {
			return StoreOrder{}, ErrIdempotencyConflict
		}
		return StoreOrder{}, fmt.Errorf("release expired CDK batch: %w", ErrResourceOperation)
	}

	if err := s.orders.MarkReleased(ctx, order.ID, event.EventID, event.FinalizedAt); err != nil {
		return s.resolveReleasedWrite(ctx, order.ID)
	}
	return s.resolveReleasedWrite(ctx, order.ID)
}

func (s *Service) ViewIssuedOrder(ctx context.Context, request ViewIssuedOrderRequest) (CustomerOrderView, error) {
	if request.OrderID == "" || request.AuthorizationDecisionRef == "" {
		return CustomerOrderView{}, fmt.Errorf("%w: issued order view requires an external authorization decision", ErrInvalidInput)
	}
	order, err := s.getOrder(ctx, request.OrderID)
	if err != nil {
		return CustomerOrderView{}, err
	}
	if order.State != OrderIssued || len(order.IssuedBatch.CDKRefs) == 0 {
		return CustomerOrderView{}, ErrCDKNotIssued
	}
	revealed, err := s.cdks.RevealIssuedBatch(ctx, RevealIssuedBatchRequest{
		OrderID:    order.ID,
		BatchRef:   order.IssuedBatch.BatchRef,
		Generation: order.IssuedBatch.Generation,
		CDKRefs:    copyCDKRefs(order.IssuedBatch.CDKRefs),
	})
	if err != nil {
		return CustomerOrderView{}, fmt.Errorf("reveal issued CDK batch: %w", ErrResourceOperation)
	}
	if err := validateRevealedBatch(revealed, order); err != nil {
		return CustomerOrderView{}, err
	}
	return CustomerOrderView{
		OrderID:   order.ID,
		Product:   order.Product,
		Quantity:  order.Quantity,
		State:     order.State,
		finalized: order.FinalizedAt,
		cdks:      copySecretCDKs(revealed.CDKs),
	}, nil
}

func canonicalCreateCommand(command CreateOrderCommand) (CreateOrderCommand, error) {
	if command.OrderID == "" || command.ProductID == "" || command.Quantity <= 0 || command.CreatedAt.IsZero() {
		return CreateOrderCommand{}, fmt.Errorf("%w: invalid create order command", ErrInvalidInput)
	}
	expiresAt := command.CreatedAt.Add(ReservationTTL)
	if !command.ExpiresAt.IsZero() && !command.ExpiresAt.Equal(expiresAt) {
		return CreateOrderCommand{}, fmt.Errorf("%w: reservation expiry must be created_at plus 5 minutes", ErrInvalidInput)
	}
	command.ExpiresAt = expiresAt
	return command, nil
}

func validateCreateFingerprint(order StoreOrder, command CreateOrderCommand) error {
	if order.ID != command.OrderID || order.Product.ID != command.ProductID || order.Quantity != command.Quantity || !order.CreatedAt.Equal(command.CreatedAt) || !order.ExpiresAt.Equal(command.ExpiresAt) {
		return ErrIdempotencyConflict
	}
	return nil
}

func validateLock(lock LockReceipt, order StoreOrder, binding ProductBinding) error {
	if lock.OrderID != order.ID || lock.BatchRef == "" || lock.Generation <= 0 || lock.Category != binding.Category || lock.SourceID != binding.SourceID || lock.Quantity != order.Quantity || !lock.ExpiresAt.Equal(order.ExpiresAt) {
		return fmt.Errorf("%w: invalid 01 batch reservation receipt", ErrMappingMismatch)
	}
	if err := validateCDKRefs(lock.CDKRefs, order.Quantity); err != nil {
		return err
	}
	return nil
}

func validateIssue(issued IssueReceipt, order StoreOrder, reacquired bool) error {
	if issued.OrderID != order.ID || issued.BatchRef == "" || issued.Generation <= 0 || issued.Category != order.Product.Category || issued.SourceID != order.Product.SourceID || issued.Quantity != order.Quantity || issued.RegistrationNote != StoreFulfillmentNote {
		return fmt.Errorf("%w: invalid 01 batch issue receipt", ErrMappingMismatch)
	}
	if err := validateCDKRefs(issued.CDKRefs, order.Quantity); err != nil {
		return err
	}
	if !reacquired {
		if issued.BatchRef != order.Lock.BatchRef || issued.Generation != order.Lock.Generation || !sameCDKRefs(issued.CDKRefs, order.Lock.CDKRefs) {
			return fmt.Errorf("%w: reserved issue returned a different batch", ErrMappingMismatch)
		}
	}
	if reacquired && (issued.BatchRef == order.Lock.BatchRef || issued.Generation <= order.Lock.Generation) {
		return fmt.Errorf("%w: released order did not receive a new batch generation", ErrMappingMismatch)
	}
	return nil
}

func validateRevealedBatch(revealed RevealedBatch, order StoreOrder) error {
	if revealed.OrderID != order.ID || revealed.BatchRef != order.IssuedBatch.BatchRef || revealed.Generation != order.IssuedBatch.Generation || !sameCDKRefs(revealed.CDKRefs, order.IssuedBatch.CDKRefs) || len(revealed.CDKs) != order.Quantity {
		return fmt.Errorf("%w: invalid revealed CDK batch", ErrStateConflict)
	}
	for _, cdk := range revealed.CDKs {
		if cdk.IsZero() {
			return fmt.Errorf("%w: empty issued CDK", ErrStateConflict)
		}
	}
	return nil
}

func validateCDKRefs(refs []CDKRef, quantity int) error {
	if quantity <= 0 || len(refs) != quantity {
		return fmt.Errorf("%w: CDK batch quantity mismatch", ErrMappingMismatch)
	}
	seen := make(map[CDKRef]struct{}, len(refs))
	for _, ref := range refs {
		if ref == "" {
			return fmt.Errorf("%w: empty CDK reference", ErrMappingMismatch)
		}
		if _, exists := seen[ref]; exists {
			return fmt.Errorf("%w: duplicate CDK reference", ErrMappingMismatch)
		}
		seen[ref] = struct{}{}
	}
	return nil
}

func validateFinalEvent(eventID EventID, orderID OrderID, finalizedAt time.Time) error {
	if eventID == "" || orderID == "" || finalizedAt.IsZero() {
		return fmt.Errorf("%w: invalid final payment event", ErrInvalidInput)
	}
	return nil
}

func (s *Service) claimFinalEvent(ctx context.Context, event FinalEventRecord) error {
	if err := s.orders.ClaimFinalEvent(ctx, event); err != nil {
		if errors.Is(err, ErrIdempotencyConflict) {
			return ErrIdempotencyConflict
		}
		return fmt.Errorf("claim final event: %w", ErrPersistence)
	}
	return nil
}

func (s *Service) getOrder(ctx context.Context, orderID OrderID) (StoreOrder, error) {
	order, err := s.orders.Get(ctx, orderID)
	if err == nil {
		return cloneOrder(order), nil
	}
	if errors.Is(err, ErrOrderNotFound) {
		return StoreOrder{}, ErrOrderNotFound
	}
	return StoreOrder{}, fmt.Errorf("read store order: %w", ErrPersistence)
}

func (s *Service) resolveSucceededWrite(ctx context.Context, orderID OrderID, issued IssueReceipt) (StoreOrder, error) {
	current, err := s.getOrder(ctx, orderID)
	if err != nil {
		return StoreOrder{}, fmt.Errorf("persist issued binding: %w", ErrPersistence)
	}
	if current.State == OrderIssued && sameIssue(current.IssuedBatch, issued) {
		return current, nil
	}
	return StoreOrder{}, fmt.Errorf("persist issued binding: %w", ErrPersistence)
}

func (s *Service) resolveReleasedWrite(ctx context.Context, orderID OrderID) (StoreOrder, error) {
	current, err := s.getOrder(ctx, orderID)
	if err != nil {
		return StoreOrder{}, fmt.Errorf("persist released order: %w", ErrPersistence)
	}
	if current.State == OrderReleased {
		return current, nil
	}
	if current.State == OrderIssued {
		return StoreOrder{}, ErrFinalStateConflict
	}
	return StoreOrder{}, fmt.Errorf("persist released order: %w", ErrPersistence)
}

func sameLock(left, right LockReceipt) bool {
	return left.OrderID == right.OrderID && left.BatchRef == right.BatchRef && left.Generation == right.Generation && left.Category == right.Category && left.SourceID == right.SourceID && left.Quantity == right.Quantity && left.ExpiresAt.Equal(right.ExpiresAt) && sameCDKRefs(left.CDKRefs, right.CDKRefs)
}

func sameIssue(left, right IssueReceipt) bool {
	return left.OrderID == right.OrderID && left.BatchRef == right.BatchRef && left.Generation == right.Generation && left.Category == right.Category && left.SourceID == right.SourceID && left.Quantity == right.Quantity && left.RegistrationNote == right.RegistrationNote && sameCDKRefs(left.CDKRefs, right.CDKRefs)
}

func sameCDKRefs(left, right []CDKRef) bool {
	if len(left) != len(right) {
		return false
	}
	for index := range left {
		if left[index] != right[index] {
			return false
		}
	}
	return true
}

func copyCDKRefs(refs []CDKRef) []CDKRef {
	return append([]CDKRef(nil), refs...)
}

func copySecretCDKs(cdks []SecretCDK) []SecretCDK {
	return append([]SecretCDK(nil), cdks...)
}

func cloneLock(lock LockReceipt) LockReceipt {
	lock.CDKRefs = copyCDKRefs(lock.CDKRefs)
	return lock
}

func cloneIssue(issue IssueReceipt) IssueReceipt {
	issue.CDKRefs = copyCDKRefs(issue.CDKRefs)
	return issue
}

func cloneOrder(order StoreOrder) StoreOrder {
	order.Lock = cloneLock(order.Lock)
	order.IssuedBatch = cloneIssue(order.IssuedBatch)
	return order
}
