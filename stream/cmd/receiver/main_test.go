package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestJournalRecoveryAndCachedOnly(t *testing.T) {
	path := filepath.Join(t.TempDir(), "effects")
	s := openLog(path)
	p := effect{[16]byte{7}, payment{81, "USD"}}
	check := func(e effect, cached bool, code int) {
		t.Helper()
		done := make(chan int, 1)
		s.commit([]work{{e, done, cached}})
		if actual := <-done; actual != code {
			t.Fatalf("got %d, expected %d", actual, code)
		}
	}
	check(p, true, 404)
	check(p, false, 200)
	check(p, false, 200)
	if err := s.f.Close(); err != nil {
		t.Fatal(err)
	}
	s = openLog(path)
	defer s.f.Close()
	check(p, true, 200)
	p.Amount++
	check(p, false, 409)
	if s.accepted.Load() != 1 {
		t.Fatal("duplicate effect")
	}
	file, _ := os.Stat(path)
	if file.Size() != recordSize {
		t.Fatal("unexpected log size")
	}
}

func TestTornTailFailsClosed(t *testing.T) {
	path := filepath.Join(t.TempDir(), "effects")
	if err := os.WriteFile(path, []byte{1}, 0600); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if recover() == nil {
			t.Fatal("truncated record was accepted")
		}
	}()
	openLog(path)
}
func TestCorruptedRecordFailsClosed(t *testing.T) {
	b := encode(effect{[16]byte{9}, payment{17, "EUR"}})
	b[20] ^= 1
	defer func() {
		if recover() == nil {
			t.Fatal("invalid checksum was accepted")
		}
	}()
	decode(b)
}
