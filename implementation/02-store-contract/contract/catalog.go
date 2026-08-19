package contract

import "fmt"

type FixedProductIDs struct {
	Plus   ProductID
	Pro5x  ProductID
	Pro20x ProductID
}

type FixedCatalog struct {
	ordered   []ProductBinding
	byProduct map[ProductID]ProductBinding
}

func NewFixedCatalog(ids FixedProductIDs) (*FixedCatalog, error) {
	bindings := []ProductBinding{
		{ProductID: ids.Plus, Category: CategoryPlus, SourceID: SourcePlus},
		{ProductID: ids.Pro5x, Category: CategoryPro5x, SourceID: SourcePro5x},
		{ProductID: ids.Pro20x, Category: CategoryPro20x, SourceID: SourcePro20x},
	}

	seen := make(map[ProductID]struct{}, len(bindings))
	for _, binding := range bindings {
		if binding.ProductID == "" {
			return nil, fmt.Errorf("%w: fixed product ID is empty", ErrInvalidInput)
		}
		if _, ok := seen[binding.ProductID]; ok {
			return nil, fmt.Errorf("%w: duplicate fixed product ID %q", ErrInvalidInput, binding.ProductID)
		}
		seen[binding.ProductID] = struct{}{}
	}

	byProduct := make(map[ProductID]ProductBinding, len(bindings))
	for _, binding := range bindings {
		byProduct[binding.ProductID] = binding
	}
	return &FixedCatalog{ordered: bindings, byProduct: byProduct}, nil
}

func (c *FixedCatalog) Resolve(productID ProductID) (ProductBinding, error) {
	if c == nil {
		return ProductBinding{}, fmt.Errorf("%w: fixed catalog is nil", ErrInvalidInput)
	}
	binding, ok := c.byProduct[productID]
	if !ok {
		return ProductBinding{}, fmt.Errorf("%w: %q", ErrUnknownProduct, productID)
	}
	return binding, nil
}

func (c *FixedCatalog) Bindings() []ProductBinding {
	if c == nil {
		return nil
	}
	result := make([]ProductBinding, len(c.ordered))
	copy(result, c.ordered)
	return result
}

func (c *FixedCatalog) DefaultSeeds() []ProductSeed {
	if c == nil {
		return nil
	}
	seeds := make([]ProductSeed, 0, len(c.ordered))
	for _, binding := range c.ordered {
		seeds = append(seeds, ProductSeed{
			ProductID: binding.ProductID,
			Category:  binding.Category,
			SourceID:  binding.SourceID,
			Status:    ProductOffShelf,
		})
	}
	return seeds
}

func validateSnapshotMapping(snapshot ProductSnapshot, binding ProductBinding) error {
	if snapshot.ID != binding.ProductID || snapshot.Category != binding.Category || snapshot.SourceID != binding.SourceID {
		return fmt.Errorf("%w: product=%q category=%q source=%q", ErrMappingMismatch, snapshot.ID, snapshot.Category, snapshot.SourceID)
	}
	if snapshot.Price.MinorUnits < 0 || snapshot.Price.Currency == "" {
		return fmt.Errorf("%w: invalid price snapshot", ErrInvalidInput)
	}
	return nil
}
