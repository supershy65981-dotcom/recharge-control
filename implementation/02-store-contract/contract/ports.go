package contract

import (
	"context"
	"time"
)

type ProductReader interface {
	Snapshot(ctx context.Context, productID ProductID) (ProductSnapshot, error)
}

// InventorySnapshot is supplied by 01 and is read-only in the store.
// ValidAvailableUnlocked means unregistered, unused, undeleted, and unreserved.
type InventorySnapshot struct {
	Category               CDKCategory
	SourceID               CDKSourceID
	ValidAvailableUnlocked int64
	ObservedAt             time.Time
	Version                string
}

type QuantityInventory struct {
	ProductID              ProductID
	Category               CDKCategory
	SourceID               CDKSourceID
	RequestedQuantity      int
	ValidAvailableUnlocked int64
	CanReserve             bool
	ObservedAt             time.Time
	Version                string
}

type ReserveBatchRequest struct {
	OrderID   OrderID
	Category  CDKCategory
	SourceID  CDKSourceID
	Quantity  int
	ExpiresAt time.Time
}

type LockReceipt struct {
	OrderID    OrderID
	BatchRef   BatchRef
	Generation int
	CDKRefs    []CDKRef
	Category   CDKCategory
	SourceID   CDKSourceID
	Quantity   int
	ExpiresAt  time.Time
}

type IssueReservedBatchRequest struct {
	OrderID          OrderID
	EventID          EventID
	BatchRef         BatchRef
	Generation       int
	ExpectedCDKRefs  []CDKRef
	RegistrationNote string
	FinalizedAt      time.Time
}

type AcquireAndIssueBatchRequest struct {
	OrderID          OrderID
	EventID          EventID
	Category         CDKCategory
	SourceID         CDKSourceID
	Quantity         int
	RegistrationNote string
	FinalizedAt      time.Time
}

type IssueReceipt struct {
	OrderID          OrderID
	BatchRef         BatchRef
	Generation       int
	CDKRefs          []CDKRef
	Category         CDKCategory
	SourceID         CDKSourceID
	Quantity         int
	RegistrationNote string
}

type ReleaseBatchRequest struct {
	OrderID         OrderID
	EventID         EventID
	BatchRef        BatchRef
	Generation      int
	ExpectedCDKRefs []CDKRef
	FinalizedAt     time.Time
}

type RevealIssuedBatchRequest struct {
	OrderID    OrderID
	BatchRef   BatchRef
	Generation int
	CDKRefs    []CDKRef
}

type RevealedBatch struct {
	OrderID    OrderID
	BatchRef   BatchRef
	Generation int
	CDKRefs    []CDKRef
	CDKs       []SecretCDK
}

// CDKResourcePort is the atomic boundary owned with 01. Batch mutations are
// all-or-nothing and idempotent by order plus their complete request fingerprint.
type CDKResourcePort interface {
	Inventory(ctx context.Context, sourceID CDKSourceID) (InventorySnapshot, error)
	// ErrNoInventory changes no 01 row. The store repository owns its durable
	// binding to the create-order fingerprint.
	ReserveBatch(ctx context.Context, request ReserveBatchRequest) (LockReceipt, error)
	IssueReservedBatch(ctx context.Context, request IssueReservedBatchRequest) (IssueReceipt, error)
	// ErrNoInventory from a released-order reacquire is retriable with the exact
	// same final-success event after inventory changes. A successful result is fixed.
	AcquireAndIssueBatch(ctx context.Context, request AcquireAndIssueBatchRequest) (IssueReceipt, error)
	ReleaseBatch(ctx context.Context, request ReleaseBatchRequest) error
	RevealIssuedBatch(ctx context.Context, request RevealIssuedBatchRequest) (RevealedBatch, error)
}

// StoreOrderRepository uses the existing non-payment order persistence. This
// contract introduces no table and stores only snapshots plus opaque CDK refs.
type StoreOrderRepository interface {
	Get(ctx context.Context, orderID OrderID) (StoreOrder, error)
	BeginCreate(ctx context.Context, order StoreOrder) error
	// MarkCreateSoldOut must compare-and-set locking to sold_out. It retains the
	// existing order fingerprint so a definitive shortage cannot later reserve
	// inventory under the same order ID.
	MarkCreateSoldOut(ctx context.Context, orderID OrderID) error
	MarkReserved(ctx context.Context, orderID OrderID, lock LockReceipt) error
	ClaimFinalEvent(ctx context.Context, event FinalEventRecord) error
	// MarkIssued must compare-and-set from awaiting_final_payment or released.
	MarkIssued(ctx context.Context, orderID OrderID, eventID EventID, issued IssueReceipt, finalizedAt time.Time) error
	MarkReleased(ctx context.Context, orderID OrderID, eventID EventID, finalizedAt time.Time) error
}
