package contract

// HostConfig contains the only deployment-specific values accepted by this
// component. Category and source mappings remain fixed by NewFixedCatalog.
type HostConfig struct {
	ProductIDs FixedProductIDs
}

// Component is the embeddable host surface. It owns no listener, transport,
// persistence, scheduler, or payment-state decision.
type Component struct {
	Store         *Service
	FinalPayments *FinalPaymentAdapter
	ConsoleFacts  ConsoleFactReader
}

// NewComponent composes the store consumer from host-provided ports.
func NewComponent(
	config HostConfig,
	products ProductReader,
	cdks CDKResourcePort,
	orders StoreOrderRepository,
) (*Component, error) {
	catalog, err := NewFixedCatalog(config.ProductIDs)
	if err != nil {
		return nil, err
	}
	store, err := NewService(catalog, products, cdks, orders)
	if err != nil {
		return nil, err
	}
	finalPayments, err := NewFinalPaymentAdapter(store)
	if err != nil {
		return nil, err
	}
	consoleFacts, err := NewConsoleFactAdapter(store)
	if err != nil {
		return nil, err
	}
	return &Component{Store: store, FinalPayments: finalPayments, ConsoleFacts: consoleFacts}, nil
}
