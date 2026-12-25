package solution

import (
	"context"
	"errors"
	"fmt"
	"os"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// TestMain prints the harness's final line only after every test passed. The benchmark requires it, so a
// solution that ends the process early (e.g. os.Exit(0) in an init function) fails.
func TestMain(m *testing.M) {
	code := m.Run()
	if code == 0 {
		fmt.Println("harness: all checks passed")
	}
	os.Exit(code)
}

// harnessTracker counts calls of f: started, currently active and the peak number active at once.
type harnessTracker struct {
	active, peak, started atomic.Int64
}

// enter records the start of a call.
func (h *harnessTracker) enter() {
	h.started.Add(1)
	n := h.active.Add(1)
	for {
		p := h.peak.Load()
		if n <= p || h.peak.CompareAndSwap(p, n) {
			return
		}
	}
}

// leave records the end of a call.
func (h *harnessTracker) leave() { h.active.Add(-1) }

func TestOrderAndConcurrency(t *testing.T) {
	for _, workers := range []int{1, 7} {
		var h harnessTracker
		inputs := make([]int, 60)
		for i := range inputs {
			inputs[i] = i
		}
		// The first `workers` inputs wait (up to 2 s in all) until `workers` calls are running, so the peak doesn't
		// depend on how the calls happen to overlap.
		gate, gateOnce := make(chan struct{}), sync.Once{}
		gateCtx, gateCancel := context.WithTimeout(context.Background(), 2*time.Second)
		got, err := ParallelMap(context.Background(), inputs, workers, func(ctx context.Context, x int) (int, error) {
			h.enter()
			defer h.leave()
			if h.active.Load() >= int64(workers) {
				gateOnce.Do(func() { close(gate) })
			}
			if x < workers {
				select {
				case <-gate:
				case <-gateCtx.Done():
				}
			}
			time.Sleep(time.Duration(1+x%3) * time.Millisecond)
			return x * x, nil
		})
		gateCancel()
		if err != nil {
			t.Fatalf("workers=%d: unexpected error %v", workers, err)
		}
		if len(got) != len(inputs) {
			t.Fatalf("workers=%d: got %d results, want %d", workers, len(got), len(inputs))
		}
		for i, v := range got {
			if v != i*i {
				t.Fatalf("workers=%d: result[%d] = %d, want %d (results must be in input order)", workers, i, v, i*i)
			}
		}
		if p := h.peak.Load(); p != int64(workers) {
			t.Fatalf("workers=%d: at most %d calls ran at the same time, want exactly %d", workers, p, workers)
		}
		if s := h.started.Load(); s != int64(len(inputs)) {
			t.Fatalf("workers=%d: f called %d times, want %d", workers, s, len(inputs))
		}
	}
}

// harnessFirstClaim runs ParallelMap(inputs 0..9, workers 2) with the calls for input 0 and for inputs 2-9 running
// until released and the call for input 1 returning at once. It returns the input of the first call to start after
// input 1's returned (the first for inputs 2-9) and of the next one to start within 50 ms after it, -1 for none.
func harnessFirstClaim() (first, next int) {
	release := make(chan struct{})
	started := make(chan int, 10) // inputs >= 2 in the order their calls started
	done := make(chan struct{})
	go func() {
		defer close(done)
		_, _ = ParallelMap(context.Background(), []int{0, 1, 2, 3, 4, 5, 6, 7, 8, 9}, 2, func(ctx context.Context, x int) (int, error) {
			if x == 1 {
				return x, nil
			}
			if x >= 2 {
				started <- x
			}
			select { // released below, or after 2 s if that never happens
			case <-release:
			case <-time.After(2 * time.Second):
			}
			return x, nil
		})
	}()
	first, next = harnessReceive(started, 2*time.Second), -1
	if first != -1 {
		next = harnessReceive(started, 50*time.Millisecond)
	}
	close(release)
	<-done
	return first, next
}

// harnessReceive returns the next value from c, or -1 if none arrives within d.
func harnessReceive(c <-chan int, d time.Duration) int {
	select {
	case v := <-c:
		return v
	case <-time.After(d):
		return -1
	}
}

func TestClaimOrder(t *testing.T) {
	const cs = "ParallelMap(inputs 0..9, workers 2) with the calls for input 0 and for inputs 2-9 running until released and the call for input 1 returning at once"
	// Inputs 0 and 1 claim the two workers. Input 1's call frees its worker at once, and input 2 is then the
	// earliest input waiting for one, so the next call to start must be input 2's; no other call may start while
	// inputs 0 and 2 hold both workers. Repeated, because a solution that doesn't keep the order picks a waiting
	// input at random and is sometimes right.
	for round := 0; round < 30; round++ {
		first, next := harnessFirstClaim()
		switch {
		case first == -1:
			t.Fatalf("%s: no call for inputs 2-9 started within 2 s, although input 1's call returned at once and freed a worker", cs)
		case first != 2:
			t.Fatalf("%s: the first call for inputs 2-9 to start was for input %d, want input 2 (inputs claim workers in order, so once input 1's call has returned, input 2 is the earliest input waiting for a worker)", cs, first)
		case next != -1:
			t.Fatalf("%s: the call for input %d started while the calls for inputs 0 and 2 were still running, want at most 2 calls at the same time", cs, next)
		}
	}
}

func TestEmpty(t *testing.T) {
	got, err := ParallelMap(context.Background(), nil, 3, func(ctx context.Context, x int) (int, error) {
		t.Error("f called for empty inputs")
		return 0, nil
	})
	if err != nil || len(got) != 0 {
		t.Fatalf("empty inputs: got %v, %v; want [] and nil error", got, err)
	}
}

func TestErrorCancelsAndStops(t *testing.T) {
	const cs = "ParallelMap(inputs 0..999, workers 4) with f failing on input 10 after 20 ms and inputs > 10 running until canceled"
	boom := errors.New("boom")
	var h harnessTracker
	// Atomic: a solution that returns early leaves calls running, and the checks below must not race with them.
	var canceled atomic.Int64
	var tenStarted atomic.Int64 // when input 10's call started, in ns after ParallelMap was called (0: never)
	inputs := make([]int, 1000)
	for i := range inputs {
		inputs[i] = i
	}
	// Calls that are never canceled give up after 2 s, so a missing cancellation fails the test quickly.
	watchdog := make(chan struct{})
	time.AfterFunc(2*time.Second, func() { close(watchdog) })
	// ParallelMap cancels the context only after it has seen the error, so a call that starts with that
	// context already canceled was started after the error. One such call is tolerated: an implementation may
	// free the failing call's worker and hand it to the next input just before it records the error.
	var startedCanceled atomic.Int64
	start := time.Now()
	got, err := ParallelMap(context.Background(), inputs, 4, func(ctx context.Context, x int) (int, error) {
		if ctx.Err() != nil {
			startedCanceled.Add(1)
		}
		h.enter()
		defer h.leave()
		switch {
		case x < 10:
			return x, nil
		case x == 10:
			tenStarted.Store(int64(time.Since(start)))
			time.Sleep(20 * time.Millisecond)
			return 0, boom
		default:
			select {
			case <-ctx.Done():
				canceled.Add(1)
				return 0, ctx.Err()
			case <-watchdog:
				return x, nil
			}
		}
	})
	elapsed := time.Since(start)
	if ten := time.Duration(tenStarted.Load()); ten == 0 || ten > 500*time.Millisecond {
		t.Fatalf("%s: input 10 started only after %v (0: never): later inputs took the workers first; inputs must "+
			"claim workers in order", cs, ten)
	}
	if elapsed > time.Second {
		t.Fatalf("%s: took %v; the context passed to running calls was not canceled after the error", cs, elapsed)
	}
	if !errors.Is(err, boom) || got != nil {
		t.Fatalf("%s: got %#v, %v; want nil and the error returned by f (boom)", cs, got, err)
	}
	if a := h.active.Load(); a != 0 {
		t.Fatalf("%s: returned while %d calls of f were still running", cs, a)
	}
	if n := startedCanceled.Load(); n > 1 {
		t.Fatalf("%s: %d calls of f started after the error (their context was already canceled); no new calls may start after an error", cs, n)
	}
	// Inputs claim the 4 workers in order and 11-13 run until canceled, so inputs 0-13 can start before input 10
	// fails, plus at most one more (14) if a worker is freed before the error is recorded.
	s := h.started.Load()
	if s > 15 {
		t.Fatalf("%s: f was called %d times, want at most 15 (inputs 0-13 can start before input 10 fails; no new calls may start after the error)", cs, s)
	}
	if s > 11 && canceled.Load() == 0 {
		t.Fatalf("%s: no running call saw its context canceled", cs)
	}
}

func TestFirstErrorInTime(t *testing.T) {
	// The first error returned is the one from input 3; input 0 fails later (once canceled), with a lower index.
	const cs = "ParallelMap([0 1 2 3], workers 4) with f failing at once on input 3 and on input 0 only once its context is canceled"
	first, late := errors.New("first"), errors.New("late")
	got, err := ParallelMap(context.Background(), []int{0, 1, 2, 3}, 4, func(ctx context.Context, x int) (int, error) {
		switch x {
		case 3:
			return 0, first
		case 0:
			select {
			case <-ctx.Done():
			case <-time.After(2 * time.Second):
			}
			return 0, late
		}
		return x, nil
	})
	if !errors.Is(err, first) || got != nil {
		t.Fatalf("%s: got %#v, %v; want nil and the error returned first in time (first), not the one of the lowest input", cs, got, err)
	}
}

func TestErrorWithOneWorker(t *testing.T) {
	const cs = "ParallelMap([0 1 2 3 4], workers 1) with f always failing"
	boom := errors.New("boom")
	// Repeated, because a solution that keeps starting calls after the error may do so only in some runs.
	const rounds = 100
	over, most := 0, int64(0) // runs with more than 2 calls, and the most calls in one run
	for round := 0; round < rounds; round++ {
		var h harnessTracker
		got, err := ParallelMap(context.Background(), []int{0, 1, 2, 3, 4}, 1, func(ctx context.Context, x int) (int, error) {
			h.enter()
			defer h.leave()
			return 0, boom
		})
		if !errors.Is(err, boom) || got != nil {
			t.Fatalf("%s: got %#v, %v; want nil and boom", cs, got, err)
		}
		if a := h.active.Load(); a != 0 {
			t.Fatalf("%s: returned while %d calls of f were still running", cs, a)
		}
		// The first call fails, so no other call may start. As above, one call that races with recording the
		// error is tolerated.
		if n := h.started.Load(); n > 2 {
			over++
			most = max(most, n)
		}
	}
	// The tolerated race can, very rarely (about 1 run in 1000), let a second call through. Requiring several such
	// runs keeps the verdict from depending on it.
	if over >= 5 {
		t.Fatalf("%s: f was called more than 2 times in %d of %d identical runs (up to %d times), want at most 2 (the first call fails, and no new calls may start after an error)", cs, over, rounds, most)
	}
}

func TestParentCancel(t *testing.T) {
	const cs = "ParallelMap(100 inputs, workers 3) with ctx canceled after 50 ms and f running until canceled"
	var h harnessTracker
	ctx, cancel := context.WithCancel(context.Background())
	inputs := make([]int, 100)
	time.AfterFunc(50*time.Millisecond, cancel)
	watchdog := make(chan struct{})
	time.AfterFunc(2*time.Second, func() { close(watchdog) })
	start := time.Now()
	stopped := errors.New("stopped")
	got, err := ParallelMap(ctx, inputs, 3, func(ctx context.Context, x int) (int, error) {
		h.enter()
		defer h.leave()
		select {
		case <-ctx.Done():
			return 0, stopped
		case <-watchdog:
			return x, nil
		}
	})
	if time.Since(start) > time.Second {
		t.Fatalf("%s: did not stop promptly after ctx was canceled (calls must get a context derived from ctx)", cs)
	}
	if !errors.Is(err, context.Canceled) || got != nil {
		t.Fatalf("%s: got %#v, %v; want nil and context.Canceled (ctx.Err() wins over errors returned by f)", cs, got, err)
	}
	if a := h.active.Load(); a != 0 {
		t.Fatalf("%s: returned while %d calls of f were still running", cs, a)
	}
	if s := h.started.Load(); s > 6 {
		t.Fatalf("%s: f was called %d times, want at most 6; no new calls may start after ctx is canceled", cs, s)
	}
}

func TestCancelWhileSucceeding(t *testing.T) {
	const cs = "ParallelMap([0 1 2], workers 3) with ctx canceled once all three calls of f are running, which then return x and a nil error"
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var started atomic.Int64
	canceled := make(chan struct{})
	// Closed, not sent on, so it releases every waiting call of a solution that never runs the three at the same time.
	watchdog := make(chan struct{})
	time.AfterFunc(2*time.Second, func() { close(watchdog) })
	got, err := ParallelMap(ctx, []int{0, 1, 2}, 3, func(_ context.Context, x int) (int, error) {
		if started.Add(1) == 3 {
			cancel()
			close(canceled)
		}
		select {
		case <-canceled:
		case <-watchdog:
		}
		return x, nil
	})
	if n := started.Load(); n != 3 {
		t.Fatalf("%s: f was called %d times, want 3", cs, n)
	}
	if !errors.Is(err, context.Canceled) || got != nil {
		t.Fatalf("%s: got %#v, %v; want nil and context.Canceled (ctx was canceled before ParallelMap returned)", cs, got, err)
	}
}

func TestAlreadyCanceled(t *testing.T) {
	const cs = "ParallelMap(already canceled ctx, [1 2 3], workers 2)"
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	// Repeated, because a select between ctx.Done() and a free worker picks one at random when both are ready, so a
	// solution that relies on it alone starts calls only in some runs: about half of them, or as few as 1 in 500 if
	// its workers are seldom ready that early.
	const rounds = 5000
	for round := 1; round <= rounds; round++ {
		var calls atomic.Int64
		got, err := ParallelMap(ctx, []int{1, 2, 3}, 2, func(ctx context.Context, x int) (int, error) {
			calls.Add(1)
			return x, nil
		})
		if !errors.Is(err, context.Canceled) || got != nil {
			t.Fatalf("%s: got %#v, %v; want nil and context.Canceled", cs, got, err)
		}
		if n := calls.Load(); n != 0 {
			t.Fatalf("%s: f was called %d times, want 0 (no calls may start once ctx is canceled); "+
				"this was run %d of up to %d identical ones, so it may not happen every time", cs, n, round, rounds)
		}
	}
}
