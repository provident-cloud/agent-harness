package httpapi

import (
	"encoding/json"
	"net/http"
)

// GetOrder serializes one order into the Order response schema.
func (s *Server) GetOrder(w http.ResponseWriter, r *http.Request) {
	order, err := s.orders.Get(r.Context(), r.PathValue("id"))
	if err != nil {
		http.Error(w, "order not found", http.StatusNotFound)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(orderResponse(order))
}
