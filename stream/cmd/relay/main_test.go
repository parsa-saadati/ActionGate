package main

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

type roundtrip func(*http.Request) (*http.Response, error)

func (f roundtrip) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
func TestNoPostRetryWhenConfirmationLost(t *testing.T) {
	attempts := 0
	r := &relay{slots: make(chan struct{}, 1), provider: &http.Client{Transport: roundtrip(func(req *http.Request) (*http.Response, error) {
		attempts++
		if req.GetBody != nil || req.Header.Get("Idempotency-Key") != "original" {
			t.Error("unexpected replay configuration")
		}
		return nil, errors.New("lost response")
	})}}
	v := r.refund(item{ID: "id", Up: "original", Amount: 10, Currency: "USD"}, time.Now())
	if attempts != 1 || v[1] != 0 || v[3] != nil {
		t.Fatal("uncertain delivery classified incorrectly")
	}
	r.refund(item{}, time.Now().Add(-30*time.Second))
	if attempts != 1 {
		t.Fatal("stale lease was used")
	}
}
func TestNoProviderCallBeforeControlCommit(t *testing.T) {
	r := &relay{workers: make(chan struct{}, 1), client: &http.Client{Transport: roundtrip(func(req *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 503, Body: io.NopCloser(strings.NewReader(""))}, nil
	})}}
	r.workers <- struct{}{}
	ch := make(chan item, 1)
	r.batch([]entry{{reply: ch}})
	if got := <-ch; got.Code != 503 || got.ID != "" || got.Retry != 1 {
		t.Fatal("uncommitted receipt")
	}
}
func TestPublicReceiptExcludesInternalFields(t *testing.T) {
	rec := httptest.NewRecorder()
	respond(rec, item{Code: 202, ID: "visible", Up: "hidden", Amount: 81, Currency: "EUR"})
	if rec.Code != 202 || strings.Contains(rec.Body.String(), "hidden") || !strings.Contains(rec.Body.String(), "visible") {
		t.Fatal("public receipt shape")
	}
}
func TestDuplicateHeadersDoNotEnterQueue(t *testing.T) {
	r := &relay{queue: make(chan entry, 1)}
	q := httptest.NewRequest("POST", "/v1/execute", strings.NewReader("{}"))
	q.Header.Add("X-Timestamp", "1")
	q.Header.Add("X-Timestamp", "2")
	rec := httptest.NewRecorder()
	r.handle(rec, q)
	if rec.Code != 422 || len(r.queue) > 0 {
		t.Fatal("duplicate signature header admitted")
	}
}
