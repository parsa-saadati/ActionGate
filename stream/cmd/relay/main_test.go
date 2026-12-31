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

func TestSlowReceiverDoesNotOccupyAdmissionSlot(t *testing.T) {
	stalled := make(chan struct{})
	started := make(chan struct{})
	r := &relay{
		workers: make(chan struct{}, 1), slots: make(chan struct{}, 1), deliveries: make(chan job, 2),
		client: &http.Client{Transport: roundtrip(func(req *http.Request) (*http.Response, error) {
			body := "{\"saved\":1}"
			if req.URL.Path == "/_stream/admit" {
				body = `{"items":[{"code":202,"id":"claim","up":"private","amount":41,"currency":"USD"}],"token":"lease"}`
			}
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body))}, nil
		})},
		provider: &http.Client{Transport: roundtrip(func(req *http.Request) (*http.Response, error) {
			close(started)
			<-stalled
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"refunded":41}`))}, nil
		})},
	}
	r.workers <- struct{}{}
	reply := make(chan item, 1)
	r.batch([]entry{{reply: reply}})
	if (<-reply).Code != 202 {
		t.Fatal("missing receipt")
	}
	done := make(chan struct{})
	go func() { r.deliver(<-r.deliveries); close(done) }()
	<-started
	select {
	case r.workers <- struct{}{}:
	default:
		t.Fatal("delivery held the admission slot")
	}
	close(stalled)
	<-done
}

func TestRequestMemoryBound(t *testing.T) {
	r := &relay{queue: make(chan entry, 1)}
	r.queuedBytes.Store(96 << 20)
	rec := httptest.NewRecorder()
	r.handle(rec, httptest.NewRequest("POST", "/v1/execute", strings.NewReader("{}")))
	if rec.Code != 503 || r.queuedBytes.Load() != 96<<20 || len(r.queue) != 0 {
		t.Fatal("byte allowance was not enforced")
	}
}
