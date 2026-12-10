This Go function sometimes crashes and sometimes returns wrong counts. Fix it and reply with the complete fixed file (standard library only, no main, no tests).

```go
package solution

import "sync"

// CountLengths returns how many strings of each length are in words.
func CountLengths(words []string) map[int]int {
	counts := map[int]int{}
	var wg sync.WaitGroup
	for _, w := range words {
		go func() {
			wg.Add(1)
			counts[len(w)]++
			wg.Done()
		}()
	}
	wg.Wait()
	return counts
}
```

The module's `go.mod` says `go 1.22`, which also sets the standard-library API level: use no language feature or standard-library API added after Go 1.22 (for example no range-over-func iterators, `slices.Sorted`, `maps.Keys` or `sync.WaitGroup.Go`).
