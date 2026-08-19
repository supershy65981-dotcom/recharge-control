package contract

import (
	"fmt"
	"time"
)

type ProductID string
type OrderID string
type EventID string
type AuthorizationDecisionRef string
type FulfillmentFactID string
type CDKCategory string
type CDKSourceID string
type CDKRef string
type BatchRef string

const (
	CategoryPlus   CDKCategory = "plus"
	CategoryPro5x  CDKCategory = "pro_5x"
	CategoryPro20x CDKCategory = "pro_20x"

	SourcePlus   CDKSourceID = "plus"
	SourcePro5x  CDKSourceID = "pro_5x"
	SourcePro20x CDKSourceID = "pro_20x"

	ReservationTTL = 5 * time.Minute
	// Historical mojibake is invalid; this literal is the exact UTF-8 business value.
	StoreFulfillmentNote = "商城自动发货"
)

type ProductStatus string

const (
	ProductOffShelf ProductStatus = "off_shelf"
	ProductOnShelf  ProductStatus = "on_shelf"
)

type Money struct {
	Currency   string
	MinorUnits int64
}

// ProductSnapshot is immutable once a store order has been created. Price is
// the editable product unit price; payment amount calculation is outside 02.
type ProductSnapshot struct {
	ID       ProductID
	Title    string
	Details  string
	Price    Money
	Status   ProductStatus
	Sort     int
	Category CDKCategory
	SourceID CDKSourceID
}

type ProductBinding struct {
	ProductID ProductID
	Category  CDKCategory
	SourceID  CDKSourceID
}

// ProductSeed leaves editable presentation fields to the existing product admin.
type ProductSeed struct {
	ProductID ProductID
	Category  CDKCategory
	SourceID  CDKSourceID
	Status    ProductStatus
}

type OrderState string

const (
	OrderLocking              OrderState = "locking"
	OrderSoldOut              OrderState = "sold_out"
	OrderAwaitingFinalPayment OrderState = "awaiting_final_payment"
	OrderReleased             OrderState = "released"
	OrderIssued               OrderState = "issued"
)

// StoreOrder contains references only. Plaintext CDKs remain behind the 01
// reveal boundary and are exposed solely through CustomerOrderView.
type StoreOrder struct {
	ID              OrderID
	Product         ProductSnapshot
	Quantity        int
	Lock            LockReceipt
	State           OrderState
	CreatedAt       time.Time
	ExpiresAt       time.Time
	FinalEventID    EventID
	FinalizedAt     time.Time
	ReleasedEventID EventID
	ReleasedAt      time.Time
	IssuedBatch     IssueReceipt
}

type CreateOrderCommand struct {
	OrderID   OrderID
	ProductID ProductID
	Quantity  int
	CreatedAt time.Time
	// ExpiresAt may be omitted. If supplied it must equal CreatedAt+ReservationTTL.
	ExpiresAt time.Time
}

// FinalPaymentSucceeded is an input fact decided by the payment owner.
type FinalPaymentSucceeded struct {
	EventID     EventID
	OrderID     OrderID
	FinalizedAt time.Time
}

// FinalPaymentExpired is an input fact decided by the payment owner.
type FinalPaymentExpired struct {
	EventID     EventID
	OrderID     OrderID
	FinalizedAt time.Time
}

type FinalEventKind string

const (
	FinalEventSucceeded FinalEventKind = "final_payment_succeeded"
	FinalEventExpired   FinalEventKind = "final_payment_expired"
)

type FinalEventRecord struct {
	EventID     EventID
	OrderID     OrderID
	Kind        FinalEventKind
	FinalizedAt time.Time
}

type FulfillmentFactKind string

const (
	FulfillmentReserved FulfillmentFactKind = "reserved"
	FulfillmentIssued   FulfillmentFactKind = "issued"
	FulfillmentReleased FulfillmentFactKind = "released"
)

// FulfillmentFact is the console's complete input surface. It contains only
// store fulfillment references and never contains payment data or CDK plaintext.
type FulfillmentFact struct {
	FactID           FulfillmentFactID
	Kind             FulfillmentFactKind
	OrderID          OrderID
	ProductID        ProductID
	Category         CDKCategory
	SourceID         CDKSourceID
	Quantity         int
	BatchRef         BatchRef
	Generation       int
	CDKRefs          []CDKRef
	RegistrationNote string
	OccurredAt       time.Time
}

func (f FulfillmentFact) String() string {
	return fmt.Sprintf("FulfillmentFact{FactID:%s Kind:%s OrderID:%s Quantity:%d CDKs:%s}", f.FactID, f.Kind, f.OrderID, f.Quantity, redactedCDK)
}

func (f FulfillmentFact) GoString() string {
	return f.String()
}

type CustomerOrderView struct {
	OrderID   OrderID
	Product   ProductSnapshot
	Quantity  int
	State     OrderState
	finalized time.Time
	cdks      []SecretCDK
}

type ViewIssuedOrderRequest struct {
	OrderID                  OrderID
	AuthorizationDecisionRef AuthorizationDecisionRef
}

func (v CustomerOrderView) FinalizedAt() time.Time {
	return v.finalized
}

// CDKsForCustomer is the only intentional batch plaintext boundary.
func (v CustomerOrderView) CDKsForCustomer() []string {
	result := make([]string, len(v.cdks))
	for index, cdk := range v.cdks {
		result[index] = cdk.reveal()
	}
	return result
}

func (v CustomerOrderView) String() string {
	return fmt.Sprintf("CustomerOrderView{OrderID:%s State:%s Quantity:%d CDKs:%s}", v.OrderID, v.State, v.Quantity, redactedCDK)
}

func (v CustomerOrderView) GoString() string {
	return v.String()
}
