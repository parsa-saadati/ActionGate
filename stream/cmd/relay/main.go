// Relay collects independently signed requests, and dispatches committed leases.
// One outgoing POST per claim. No HTTP call occurs inside the DB transaction.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"
)

const agent = "10000000-0000-4000-8000-000000000013"
const control = "http://gateway:8000"
const receiver = "http://stream-receiver:8000/api/refunds"
const maxBatch = 128

type item struct {
	Code     int             `json:"code"`
	ID       string          `json:"id"`
	Up       string          `json:"up"`
	Amount   int64           `json:"amount"`
	Currency string          `json:"currency"`
	Retry    int             `json:"retry"`
	Status   string          `json:"status"`
	Error    string          `json:"error"`
	Body     json.RawMessage `json:"body"`
}
type entry struct {
	packet [4]string
	reply  chan item
}
type group struct {
	Items []item
	Token string
}
type job struct {
	token  string
	claims []item
	start  time.Time
}
type relay struct {
	deliveries       chan job
	queuedBytes      atomic.Int64
	batchWait        time.Duration
	token, secret    string
	client, provider *http.Client
	queue            chan entry
	workers          chan struct{}
	slots            chan struct{}
}

func transport(n int) *http.Client {
	return &http.Client{Timeout: 12 * time.Second, Transport: &http.Transport{
		MaxConnsPerHost: n, MaxIdleConnsPerHost: n, MaxIdleConns: n, IdleConnTimeout: 2 * time.Second,
		DisableCompression: true}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}
func (r *relay) rpc(path string, body any, reply any) error {
	data, err := json.Marshal(body)
	if err != nil {
		return err
	}
	req, err := http.NewRequest("POST", control+"/_stream/"+path, bytes.NewReader(data))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Stream-Token", r.token)
	res, err := r.client.Do(req)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		return fmt.Errorf("control returned %d", res.StatusCode)
	}
	return json.NewDecoder(io.LimitReader(res.Body, 4<<20)).Decode(reply)
}

func (r *relay) refund(it item, start time.Time) [4]any {
	r.slots <- struct{}{}
	defer func() { <-r.slots }()
	t := time.Now()
	result := [4]any{it.ID, 0, 0, nil}
	if time.Since(start) > 18*time.Second {
		return result
	}
	data, _ := json.Marshal(map[string]any{"amount": it.Amount, "currency": it.Currency})
	req, _ := http.NewRequest("POST", receiver, bytes.NewReader(data))
	// Never automatically replay a POST on a stale keep-alive connection.
	req.GetBody = nil
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Chaos-Token", r.secret)
	req.Header.Set("X-Chaos-Environment", "10000000-0000-4000-8000-000000000001")
	req.Header.Set("Idempotency-Key", it.Up)
	req.Header.Set("X-Chaos-Attempt", "1")
	resp, err := r.provider.Do(req)
	if err == nil {
		defer resp.Body.Close()
		result[1] = resp.StatusCode
		var body struct{ Refunded int64 }
		b, e := io.ReadAll(io.LimitReader(resp.Body, 4096))
		if e == nil && len(b) < 4096 && json.Unmarshal(b, &body) == nil && body.Refunded > 0 {
			result[3] = body.Refunded
		}
	}
	result[2] = time.Since(t).Microseconds()
	return result
}

func (r *relay) batch(entries []entry) {
	defer func() {
		for _, e := range entries {
			r.queuedBytes.Add(-int64(len(e.packet[3])))
		}
		<-r.workers
	}()
	start := time.Now()
	packets := make([][4]string, len(entries))
	for i, e := range entries {
		packets[i] = e.packet
	}
	var grant group
	err := r.rpc("admit", packets, &grant)
	if err != nil || len(grant.Items) != len(entries) {
		log.Printf("admission not confirmed: %v", err)
		for _, e := range entries {
			e.reply <- item{Code: 503, Error: "unavailable", Retry: 1}
		}
		return
	}
	var claims []item
	for i, it := range grant.Items {
		entries[i].reply <- it
		if it.Up != "" && it.Code == 202 && it.ID != "" {
			claims = append(claims, it)
		}
	}
	if grant.Token == "" || len(claims) == 0 {
		return
	}
	// Once the lease has committed, a slow receiver must not occupy an
	// admission lane. The bounded queue preserves backpressure on a real outage.
	r.deliveries <- job{grant.Token, claims, start}
}

func (r *relay) deliver(j job) {
	claims, start := j.claims, j.start
	answers := make([][4]any, len(claims))
	var wg sync.WaitGroup
	for i, it := range claims {
		wg.Add(1)
		go func() { defer wg.Done(); answers[i] = r.refund(it, start) }()
	}
	wg.Wait()
	payload := map[string]any{"token": j.token, "items": answers}
	for try := 0; try < 4; try++ {
		var ack struct{ Saved int }
		err := r.rpc("finish", payload, &ack)
		if err == nil {
			return
		}
		time.Sleep(time.Duration(50<<try) * time.Millisecond)
	}
	log.Print("result group unconfirmed after retry budget")
}
func (r *relay) collect(ctx context.Context) {
	for {
		var first entry
		select {
		case <-ctx.Done():
			return
		case first = <-r.queue:
		}
		es := make([]entry, 1, maxBatch)
		es[0] = first
		timer := time.NewTimer(r.batchWait)
	gather:
		for len(es) < maxBatch {
			select {
			case e := <-r.queue:
				es = append(es, e)
			case <-timer.C:
				break gather
			}
		}
		timer.Stop()
		r.workers <- struct{}{}
		go r.batch(es)
	}
}
func respond(w http.ResponseWriter, it item) {
	if it.Code < 100 || it.Code > 599 {
		it = item{Code: 503, Error: "unavailable", Retry: 1}
	}
	w.Header().Set("Content-Type", "application/json")
	if it.Retry > 0 {
		w.Header().Set("Retry-After", strconv.Itoa(it.Retry))
	}
	if it.Code == 200 {
		w.Header().Set("X-ActionGate-Deduplicated", "true")
	}
	body := it.Body
	if len(body) == 0 {
		if it.Status == "" {
			it.Status = "queued"
		}
		if it.Error == "" {
			body, _ = json.Marshal(map[string]string{"action_id": it.ID, "status": it.Status})
		} else {
			msg := strings.ReplaceAll(it.Error, "_", " ")
			v := map[string]string{"code": it.Error, "message": strings.ToUpper(msg[:1]) + msg[1:]}
			if it.ID != "" {
				v["action_id"] = it.ID
			}
			body, _ = json.Marshal(v)
		}
	}
	w.Header().Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(it.Code)
	w.Write(body)
}
func (r *relay) handle(w http.ResponseWriter, q *http.Request) {
	for _, values := range q.Header {
		if len(values) > 1 {
			respond(w, item{Code: 422, Error: "invalid_request"})
			return
		}
	}
	b, err := io.ReadAll(http.MaxBytesReader(w, q.Body, 65536))
	if err != nil || !utf8.Valid(b) {
		respond(w, item{Code: 422, Error: "invalid_request"})
		return
	}
	size := int64(len(b))
	if r.queuedBytes.Add(size) > 96<<20 {
		r.queuedBytes.Add(-size)
		respond(w, item{Code: 503, Error: "unavailable", Retry: 1})
		return
	}
	e := entry{[4]string{q.Header.Get("X-Timestamp"), q.Header.Get("X-Signature-256"), q.Header.Get("Idempotency-Key"), string(b)}, make(chan item, 1)}
	select {
	case r.queue <- e:
	default:
		r.queuedBytes.Add(-size)
		respond(w, item{Code: 503, Error: "unavailable", Retry: 1})
		return
	}
	select {
	case it := <-e.reply:
		respond(w, it)
	case <-q.Context().Done():
	}
}
func option(name string, fallback, limit int) int {
	value := os.Getenv(name)
	if value == "" {
		return fallback
	}
	n, err := strconv.Atoi(value)
	if err != nil || n < 1 || n > limit {
		log.Fatalf("invalid %s", name)
	}
	return n
}
func main() {
	calls := option("AG_STREAM_HTTP_SLOTS", 512, 2048)
	r := &relay{
		token: os.Getenv("AG_STREAM_TOKEN"), secret: os.Getenv("STREAM_RECEIVER_TOKEN"),
		client: transport(48), provider: transport(calls),
		queue:   make(chan entry, option("AG_STREAM_PENDING", 24576, 32768)),
		workers: make(chan struct{}, 20), slots: make(chan struct{}, calls),
		deliveries: make(chan job, option("AG_STREAM_GROUPS", 192, 256)),
		batchWait:  time.Duration(option("AG_STREAM_WAIT_MS", 22, 50)) * time.Millisecond,
	}
	for range 16 {
		go func() {
			for j := range r.deliveries {
				r.deliver(j)
			}
		}()
	}
	if len(r.secret) < 32 || len(r.token) < 32 || r.secret == r.token {
		log.Fatal("two independent service credentials required")
	}
	go r.collect(context.Background())
	u, _ := url.Parse(control)
	proxy := httputil.NewSingleHostReverseProxy(u)
	server := &http.Server{Addr: ":8000", ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 15 * time.Second, IdleTimeout: 90 * time.Second, MaxHeaderBytes: 32768, Handler: http.HandlerFunc(func(w http.ResponseWriter, q *http.Request) {
		if strings.HasPrefix(q.URL.Path, "/_stream") {
			http.NotFound(w, q)
			return
		}
		q.Header.Del("X-Stream-Token")
		if q.Method == "POST" && q.URL.Path == "/v1/execute" && q.Header.Get("X-Agent-Id") == agent {
			r.handle(w, q)
			return
		}
		proxy.ServeHTTP(w, q)
	})}
	if err := server.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
		log.Fatal(err)
	}
}
