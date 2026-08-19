package contract

import (
	"context"
	"fmt"
	"strconv"
	"strings"
	"time"
)

// ConsoleFactReader is the console's read-only store boundary. It exposes no
// final-payment input and no CDK mutation capability.
type ConsoleFactReader interface {
	FactsForOrder(ctx context.Context, orderID OrderID) ([]FulfillmentFact, error)
}

type ConsoleFactAdapter struct {
	service *Service
}

func NewConsoleFactAdapter(service *Service) (*ConsoleFactAdapter, error) {
	if service == nil {
		return nil, ErrInvalidInput
	}
	return &ConsoleFactAdapter{service: service}, nil
}

func (a *ConsoleFactAdapter) FactsForOrder(ctx context.Context, orderID OrderID) ([]FulfillmentFact, error) {
	if a == nil || a.service == nil || orderID == "" {
		return nil, fmt.Errorf("%w: invalid console fact request", ErrInvalidInput)
	}
	order, err := a.service.getOrder(ctx, orderID)
	if err != nil {
		return nil, err
	}
	return factsFromOrder(order)
}

func factsFromOrder(order StoreOrder) ([]FulfillmentFact, error) {
	if order.Quantity <= 0 {
		return nil, fmt.Errorf("%w: order quantity is invalid", ErrStateConflict)
	}
	if order.Lock.BatchRef == "" {
		if order.State == OrderLocking || order.State == OrderSoldOut {
			return []FulfillmentFact{}, nil
		}
		return nil, fmt.Errorf("%w: persisted order has no reservation", ErrStateConflict)
	}
	if err := validateCDKRefs(order.Lock.CDKRefs, order.Quantity); err != nil {
		return nil, err
	}

	facts := []FulfillmentFact{newFulfillmentFact(
		FulfillmentReserved,
		makeFulfillmentFactID(FulfillmentReserved, string(order.ID), strconv.Itoa(order.Lock.Generation), string(order.Lock.BatchRef)),
		order,
		order.Lock.BatchRef,
		order.Lock.Generation,
		order.Lock.CDKRefs,
		"",
		order.CreatedAt,
	)}

	reacquired := order.State == OrderIssued && order.IssuedBatch.Generation > order.Lock.Generation
	if !order.ReleasedAt.IsZero() {
		facts = append(facts, newFulfillmentFact(
			FulfillmentReleased,
			makeFulfillmentFactID(FulfillmentReleased, string(order.ID), string(order.ReleasedEventID)),
			order,
			order.Lock.BatchRef,
			order.Lock.Generation,
			order.Lock.CDKRefs,
			"",
			order.ReleasedAt,
		))
	} else if reacquired {
		facts = append(facts, newFulfillmentFact(
			FulfillmentReleased,
			makeFulfillmentFactID(FulfillmentReleased, string(order.ID), strconv.Itoa(order.Lock.Generation), string(order.Lock.BatchRef)),
			order,
			order.Lock.BatchRef,
			order.Lock.Generation,
			order.Lock.CDKRefs,
			"",
			order.ExpiresAt,
		))
	}

	if order.State == OrderIssued {
		if err := validateCDKRefs(order.IssuedBatch.CDKRefs, order.Quantity); err != nil {
			return nil, err
		}
		if order.IssuedBatch.Generation != order.Lock.Generation {
			facts = append(facts, newFulfillmentFact(
				FulfillmentReserved,
				makeFulfillmentFactID(FulfillmentReserved, string(order.ID), strconv.Itoa(order.IssuedBatch.Generation), string(order.IssuedBatch.BatchRef)),
				order,
				order.IssuedBatch.BatchRef,
				order.IssuedBatch.Generation,
				order.IssuedBatch.CDKRefs,
				"",
				order.FinalizedAt,
			))
		}
		facts = append(facts, newFulfillmentFact(
			FulfillmentIssued,
			makeFulfillmentFactID(FulfillmentIssued, string(order.ID), string(order.FinalEventID)),
			order,
			order.IssuedBatch.BatchRef,
			order.IssuedBatch.Generation,
			order.IssuedBatch.CDKRefs,
			order.IssuedBatch.RegistrationNote,
			order.FinalizedAt,
		))
	}

	return facts, nil
}

func makeFulfillmentFactID(kind FulfillmentFactKind, parts ...string) FulfillmentFactID {
	var builder strings.Builder
	builder.WriteString(string(kind))
	for _, part := range parts {
		builder.WriteByte('|')
		builder.WriteString(strconv.Itoa(len(part)))
		builder.WriteByte(':')
		builder.WriteString(part)
	}
	return FulfillmentFactID(builder.String())
}

func newFulfillmentFact(
	kind FulfillmentFactKind,
	factID FulfillmentFactID,
	order StoreOrder,
	batchRef BatchRef,
	generation int,
	refs []CDKRef,
	note string,
	occurredAt time.Time,
) FulfillmentFact {
	return FulfillmentFact{
		FactID:           factID,
		Kind:             kind,
		OrderID:          order.ID,
		ProductID:        order.Product.ID,
		Category:         order.Product.Category,
		SourceID:         order.Product.SourceID,
		Quantity:         order.Quantity,
		BatchRef:         batchRef,
		Generation:       generation,
		CDKRefs:          copyCDKRefs(refs),
		RegistrationNote: note,
		OccurredAt:       occurredAt,
	}
}
