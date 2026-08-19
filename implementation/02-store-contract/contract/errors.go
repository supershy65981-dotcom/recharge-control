package contract

import "errors"

var (
	ErrInvalidInput         = errors.New("invalid input")
	ErrUnknownProduct       = errors.New("unknown fixed product")
	ErrMappingMismatch      = errors.New("product and CDK source mapping mismatch")
	ErrProductOffShelf      = errors.New("product is off shelf")
	ErrSoldOut              = errors.New("product is sold out")
	ErrNoInventory          = errors.New("no valid available unlocked CDK")
	ErrReacquireUnavailable = errors.New("released order cannot reacquire its full CDK batch from current inventory")
	ErrReservationReleased  = errors.New("reservation was already released")
	ErrPrematureRelease     = errors.New("release fact precedes reservation expiry")
	ErrOrderNotFound        = errors.New("store order not found")
	ErrIdempotencyConflict  = errors.New("idempotency conflict")
	ErrFinalStateConflict   = errors.New("conflicting final payment state")
	ErrCDKNotIssued         = errors.New("CDK has not been issued")
	ErrStateConflict        = errors.New("state conflict")
	ErrResourceOperation    = errors.New("CDK resource operation failed")
	ErrPersistence          = errors.New("store persistence operation failed")
	ErrProductRead          = errors.New("product snapshot read failed")
)
