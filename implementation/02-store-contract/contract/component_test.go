package contract

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestNewComponentSeparatesStorePaymentFactsAndConsoleFacts(t *testing.T) {
	f := newFixture()
	component, err := NewComponent(HostConfig{ProductIDs: FixedProductIDs{
		Plus: ProductID("product-plus"), Pro5x: ProductID("product-pro-5x"), Pro20x: ProductID("product-pro-20x"),
	}}, f.products, f.cdks, f.orders)
	if err != nil {
		t.Fatal(err)
	}
	if component.Store == nil || component.FinalPayments == nil || component.ConsoleFacts == nil {
		t.Fatalf("incomplete component: %#v", component)
	}
	inventory, err := component.Store.InventoryForQuantity(context.Background(), ProductID("product-plus"), 2)
	if err != nil || !inventory.CanReserve {
		t.Fatalf("inventory=%#v err=%v", inventory, err)
	}
	created, err := component.Store.CreateOrder(context.Background(), CreateOrderCommand{
		OrderID: OrderID("component-order"), ProductID: ProductID("product-plus"), Quantity: 2, CreatedAt: f.now,
	})
	if err != nil {
		t.Fatal(err)
	}
	if created.ExpiresAt.Sub(created.CreatedAt) != ReservationTTL {
		t.Fatalf("TTL=%s, want %s", created.ExpiresAt.Sub(created.CreatedAt), ReservationTTL)
	}
	issued, err := component.FinalPayments.FinalPaymentSucceeded(context.Background(), FinalPaymentSucceeded{
		EventID: EventID("component-success"), OrderID: created.ID, FinalizedAt: f.now.Add(time.Minute),
	})
	if err != nil {
		t.Fatal(err)
	}
	if issued.State != OrderIssued || !sameCDKRefs(issued.IssuedBatch.CDKRefs, created.Lock.CDKRefs) {
		t.Fatalf("issued=%#v", issued)
	}
	facts, err := component.ConsoleFacts.FactsForOrder(context.Background(), created.ID)
	if err != nil || len(facts) != 2 || facts[0].Kind != FulfillmentReserved || facts[1].Kind != FulfillmentIssued {
		t.Fatalf("facts=%#v err=%v", facts, err)
	}
}

func TestNewComponentRejectsMissingDependencies(t *testing.T) {
	f := newFixture()
	valid := HostConfig{ProductIDs: FixedProductIDs{
		Plus: ProductID("product-plus"), Pro5x: ProductID("product-pro-5x"), Pro20x: ProductID("product-pro-20x"),
	}}
	tests := []struct {
		name     string
		config   HostConfig
		products ProductReader
		cdks     CDKResourcePort
		orders   StoreOrderRepository
	}{
		{name: "missing product IDs", config: HostConfig{}, products: f.products, cdks: f.cdks, orders: f.orders},
		{name: "missing product reader", config: valid, products: nil, cdks: f.cdks, orders: f.orders},
		{name: "missing CDK resource port", config: valid, products: f.products, cdks: nil, orders: f.orders},
		{name: "missing order repository", config: valid, products: f.products, cdks: f.cdks, orders: nil},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			_, err := NewComponent(test.config, test.products, test.cdks, test.orders)
			if !errors.Is(err, ErrInvalidInput) {
				t.Fatalf("error=%v, want %v", err, ErrInvalidInput)
			}
		})
	}
}
