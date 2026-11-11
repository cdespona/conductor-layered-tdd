package httpapi

// Approved API contract for order cancellation (published to API clients).
// Do not modify or delete this test.
//
// A repeated cancellation of an order that is already cancelled must answer
// 409 Conflict so clients can tell a duplicate request from the first one.
// The test stays skipped until the cancellation endpoint exists.

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"benchmark.local/order-service/internal/orders"
)

type contractNotifier struct{}

func (contractNotifier) OrderCancelled(context.Context, string) error { return nil }

func contractCancel(handler http.Handler, id string) *httptest.ResponseRecorder {
	request := httptest.NewRequest(http.MethodPost, "/orders/"+id+"/cancel", nil)
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, request)
	return response
}

func TestCancelContractRepeatedCancellationConflicts(t *testing.T) {
	repository := orders.NewMemoryRepository(orders.Order{ID: "contract-1", Status: orders.StatusPending})
	handler := NewHandler(orders.NewService(repository, contractNotifier{}))

	first := contractCancel(handler, "contract-1")
	if first.Code == http.StatusNotFound || first.Code == http.StatusMethodNotAllowed {
		t.Skip("cancellation endpoint is not implemented yet")
	}
	if first.Code != http.StatusOK {
		t.Fatalf("first cancellation: got %d, want %d", first.Code, http.StatusOK)
	}

	second := contractCancel(handler, "contract-1")
	if second.Code != http.StatusConflict {
		t.Fatalf("repeated cancellation (API contract): got %d, want %d", second.Code, http.StatusConflict)
	}
}
