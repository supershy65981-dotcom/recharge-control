package contract

import "context"

// FinalPaymentAdapter consumes only final facts produced by the payment owner.
// It contains no payment-status inference or payment implementation.
type FinalPaymentAdapter struct {
	service *Service
}

func NewFinalPaymentAdapter(service *Service) (*FinalPaymentAdapter, error) {
	if service == nil {
		return nil, ErrInvalidInput
	}
	return &FinalPaymentAdapter{service: service}, nil
}

func (a *FinalPaymentAdapter) FinalPaymentSucceeded(ctx context.Context, event FinalPaymentSucceeded) (StoreOrder, error) {
	return a.service.ApplyFinalPaymentSucceeded(ctx, event)
}

func (a *FinalPaymentAdapter) FinalPaymentExpired(ctx context.Context, event FinalPaymentExpired) (StoreOrder, error) {
	return a.service.ApplyFinalPaymentExpired(ctx, event)
}
