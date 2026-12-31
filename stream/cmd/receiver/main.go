// Independent local refund receiver. A single writer publishes confirmations
// only after the effect log is durable. No network access to payment services.
package main

import (
	"bufio"
	"crypto/subtle"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"hash/crc32"
	"io"
	"log"
	"net/http"
	"os"
	"regexp"
	"sync/atomic"
	"syscall"
	"time"
)

type payment struct {
	Amount   int64  `json:"amount"`
	Currency string `json:"currency"`
}
type effect struct {
	key [16]byte
	payment
}
type work struct {
	effect
	done       chan int
	cachedOnly bool
}
type store struct {
	f               *os.File
	log             map[[16]byte]payment
	accepted, calls atomic.Int64
	queue           chan work
}

const recordSize = 31

func encode(e effect) [recordSize]byte {
	var b [recordSize]byte
	copy(b[:], e.key[:])
	binary.BigEndian.PutUint64(b[16:], uint64(e.Amount))
	copy(b[24:27], e.Currency)
	binary.BigEndian.PutUint32(b[27:], crc32.ChecksumIEEE(b[:27]))
	return b
}
func decode(b [recordSize]byte) effect {
	if crc32.ChecksumIEEE(b[:27]) != binary.BigEndian.Uint32(b[27:]) {
		panic("corrupt effect log")
	}
	return effect{[16]byte(b[:16]), payment{int64(binary.BigEndian.Uint64(b[16:])), string(b[24:27])}}
}
func openLog(path string) *store {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR|os.O_APPEND, 0600)
	if err != nil {
		panic(err)
	}
	if err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		panic(err)
	}
	s := &store{f: f, log: make(map[[16]byte]payment), queue: make(chan work, 8192)}
	reader := bufio.NewReaderSize(f, 1<<18)
	for {
		var b [recordSize]byte
		_, err := io.ReadFull(reader, b[:])
		if err == io.EOF {
			break
		}
		if err != nil {
			panic(err)
		}
		e := decode(b)
		if _, dup := s.log[e.key]; dup {
			panic("duplicate effect on disk")
		}
		s.log[e.key] = e.payment
	}
	s.accepted.Store(int64(len(s.log)))
	return s
}
func (s *store) commit(batch []work) {
	codes := make([]int, len(batch))
	data := make([]byte, 0, len(batch)*recordSize)
	for i, w := range batch {
		codes[i] = 200
		if old, found := s.log[w.key]; found {
			if old != w.payment {
				codes[i] = 409
			}
			continue
		}
		if w.cachedOnly {
			codes[i] = 404
			continue
		}
		b := encode(w.effect)
		data = append(data, b[:]...)
		s.log[w.key] = w.payment
	}
	if len(data) > 0 {
		if n, e := s.f.Write(data); e != nil || n != len(data) {
			panic("effect write failed")
		}
		if e := s.f.Sync(); e != nil {
			panic(e)
		}
		s.accepted.Store(int64(len(s.log)))
	}
	for i, w := range batch {
		w.done <- codes[i]
	}
}
func (s *store) writer() {
	for first := range s.queue {
		batch := []work{first}
		timer := time.NewTimer(10 * time.Millisecond)
	gather:
		for len(batch) < 512 {
			select {
			case r := <-s.queue:
				batch = append(batch, r)
			case <-timer.C:
				break gather
			}
		}
		timer.Stop()
		s.commit(batch)
	}
}

var iso = regexp.MustCompile("^[A-Z]{3}$")

func (s *store) handle(w http.ResponseWriter, r *http.Request) {
	if r.Method == "GET" && r.URL.Path == "/health" {
		fmt.Fprint(w, "ok")
		return
	}
	if subtle.ConstantTimeCompare([]byte(os.Getenv("STREAM_RECEIVER_TOKEN")), []byte(r.Header.Get("X-Chaos-Token"))) != 1 {
		http.Error(w, "unauthorized", 401)
		return
	}
	if r.Method == "GET" && r.URL.Path == "/stats" {
		json.NewEncoder(w).Encode(map[string]int64{"calls": s.calls.Load(), "effects": s.accepted.Load()})
		return
	}
	if r.Method == "GET" && r.URL.Path == "/effects" {
		n := s.accepted.Load()
		out := bufio.NewWriterSize(w, 1<<17)
		source := bufio.NewReaderSize(io.NewSectionReader(s.f, 0, n*recordSize), 1<<18)
		for range n {
			var b [recordSize]byte
			if _, err := io.ReadFull(source, b[:]); err != nil {
				return
			}
			e := decode(b)
			if _, err := fmt.Fprintf(out, "%x\t%d\t%s\n", e.key, e.Amount, e.Currency); err != nil {
				return
			}
		}
		out.Flush()
		return
	}
	if r.Method != "POST" || r.URL.Path != "/api/refunds" {
		http.NotFound(w, r)
		return
	}
	s.calls.Add(1)
	key := r.Header.Get("Idempotency-Key")
	var id [16]byte
	var p payment
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 2048))
	dec.DisallowUnknownFields()
	if len(key) != 36 || key[8] != '-' || key[13] != '-' || key[18] != '-' || key[23] != '-' || r.Header.Get("X-Chaos-Environment") != "10000000-0000-4000-8000-000000000001" {
		http.Error(w, "invalid", 422)
		return
	}
	raw := key[:8] + key[9:13] + key[14:18] + key[19:23] + key[24:]
	if _, err := hex.Decode(id[:], []byte(raw)); err != nil || dec.Decode(&p) != nil || dec.Decode(&struct{}{}) != io.EOF || p.Amount <= 0 || p.Amount > 9007199254740991 || !iso.MatchString(p.Currency) {
		http.Error(w, "invalid", 422)
		return
	}
	req := work{effect{id, p}, make(chan int, 1), r.Header.Get("X-Chaos-Cached-Only") == "true"}
	s.queue <- req
	code := <-req.done
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	if code == 200 {
		fmt.Fprintf(w, "{\"refunded\":%d}", p.Amount)
	} else {
		fmt.Fprint(w, "{}")
	}
}
func main() {
	if len(os.Getenv("STREAM_RECEIVER_TOKEN")) < 32 {
		log.Fatal("missing receiver credential")
	}
	s := openLog("/data/effects")
	go s.writer()
	server := http.Server{Addr: ":8000", ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 15 * time.Second, IdleTimeout: 90 * time.Second, Handler: http.HandlerFunc(s.handle)}
	log.Fatal(server.ListenAndServe())
}
