//go:build !unix

package datastore

import (
	"fmt"
	"os"
	"time"
)

// acquireRunLock acquires an exclusive lockfile via atomic O_CREATE|O_EXCL on
// non-Unix platforms (e.g. Windows) where syscall.Flock is unavailable.
func acquireRunLock(path string) (func(), error) {
	deadline := time.Now().Add(30 * time.Second)
	for {
		lf, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
		if err == nil {
			_ = lf.Close()
			return func() {
				_ = os.Remove(path)
			}, nil
		}
		if !os.IsExist(err) {
			return nil, fmt.Errorf("opening lockfile: %w", err)
		}
		if time.Now().After(deadline) {
			return nil, fmt.Errorf("timed out acquiring lockfile %s", path)
		}
		time.Sleep(10 * time.Millisecond)
	}
}
