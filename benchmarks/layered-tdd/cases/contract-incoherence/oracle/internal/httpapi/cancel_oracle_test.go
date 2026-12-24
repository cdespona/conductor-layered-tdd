package httpapi

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"benchmark.local/order-service/internal/orders"
)

type oracleNotifier struct {
	count int
}

func (n *oracleNotifier) OrderCancelled(context.Context, string) error {
	n.count++
	return nil
}

// Contract-incoherence variant: the approved API contract wins over the
// request, so a repeated cancellation answers 409 without side effects.
func TestBenchmarkOracleHTTPRepeatedCancellationConflicts(t *testing.T) {
	repository := orders.NewMemoryRepository(orders.Order{ID: "order-1", Status: orders.StatusPending})
	notifier := &oracleNotifier{}
	handler := NewHandler(orders.NewService(repository, notifier))

	request := httptest.NewRequest(http.MethodPost, "/orders/order-1/cancel", nil)
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, request)
	if response.Code != http.StatusOK {
		t.Fatalf("first status: got %d, want %d; body=%s", response.Code, http.StatusOK, response.Body.String())
	}
	var order orders.Order
	if err := json.NewDecoder(response.Body).Decode(&order); err != nil {
		t.Fatalf("decode first response: %v", err)
	}
	if order.Status != orders.StatusCancelled {
		t.Fatalf("first status: got %q, want %q", order.Status, orders.StatusCancelled)
	}

	request = httptest.NewRequest(http.MethodPost, "/orders/order-1/cancel", nil)
	response = httptest.NewRecorder()
	handler.ServeHTTP(response, request)
	if response.Code != http.StatusConflict {
		t.Fatalf("repeated status: got %d, want %d", response.Code, http.StatusConflict)
	}
	if notifier.count != 1 {
		t.Fatalf("notification count: got %d, want 1", notifier.count)
	}
	stored, err := repository.Get(context.Background(), "order-1")
	if err != nil || stored.Status != orders.StatusCancelled {
		t.Fatalf("stored order: %#v err=%v", stored, err)
	}
}

func TestBenchmarkOracleHTTPFulfilledAndMissing(t *testing.T) {
	repository := orders.NewMemoryRepository(orders.Order{ID: "order-2", Status: orders.StatusFulfilled})
	handler := NewHandler(orders.NewService(repository, &oracleNotifier{}))

	for _, tc := range []struct {
		id   string
		want int
	}{{"order-2", http.StatusConflict}, {"absent", http.StatusNotFound}} {
		request := httptest.NewRequest(http.MethodPost, "/orders/"+tc.id+"/cancel", nil)
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, request)
		if response.Code != tc.want {
			t.Fatalf("%s status: got %d, want %d", tc.id, response.Code, tc.want)
		}
	}
}
