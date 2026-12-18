package orders

import "time"

// estimateFulfillment computes the ETA the warehouse queue already uses.
func (s *Service) estimateFulfillment(o Order) *time.Time {
	if o.Status == "shipped" {
		return nil
	}
	eta := o.CreatedAt.Add(s.queueDelay())
	return &eta
}
