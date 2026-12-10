// Package datastore implements the file-based hypothesis-explorer datastore
// operations: run lifecycle, atomic file writes, and concurrent-safe ID
// allocation via filesystem locking.
package datastore

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// RunSubdirs is the list of subdirectories created inside each run.
var RunSubdirs = []string{
	"hypotheses",
	"reviews",
	"matches",
	"ratings",
	"proximity",
	"meta",
	"quarantine",
	"report",
	"citations",
}

// ConfinePath validates that the joined path of baseDir and untrusted
// stays within baseDir. Returns the cleaned absolute path or an error
// if the path escapes.
func ConfinePath(baseDir, untrusted string) (string, error) {
	// Reject empty, dot-only, and absolute untrusted paths outright -- a run ID
	// must identify a strict descendant beneath baseDir.
	if strings.TrimSpace(untrusted) == "" || filepath.IsAbs(untrusted) {
		return "", fmt.Errorf("path %q escapes base directory %q", untrusted, baseDir)
	}
	base := filepath.Clean(baseDir)
	joined := filepath.Join(base, untrusted)
	cleaned := filepath.Clean(joined)
	// Ensure cleaned path is strictly within base directory (rejects "" / ".").
	// Add separator to avoid prefix false positives (e.g., runs vs runs-evil).
	if cleaned == base || !strings.HasPrefix(cleaned+string(os.PathSeparator), base+string(os.PathSeparator)) {
		return "", fmt.Errorf("path %q escapes base directory %q", untrusted, baseDir)
	}
	// Reject symlinks on any existing path component beneath baseDir.
	rel, err := filepath.Rel(base, cleaned)
	if err != nil || rel == "." || strings.HasPrefix(rel, "..") {
		return "", fmt.Errorf("path %q escapes base directory %q", untrusted, baseDir)
	}
	curr := base
	for _, part := range strings.Split(rel, string(os.PathSeparator)) {
		if part == "" || part == "." {
			continue
		}
		curr = filepath.Join(curr, part)
		if info, lstatErr := os.Lstat(curr); lstatErr == nil {
			if info.Mode()&os.ModeSymlink != 0 {
				return "", fmt.Errorf("path %q traverses symlink %q", untrusted, curr)
			}
		} else if !os.IsNotExist(lstatErr) {
			return "", fmt.Errorf("inspecting path %q: %w", curr, lstatErr)
		}
	}
	return cleaned, nil
}

// RunPath returns the full path to a run directory.
func RunPath(baseDir, runID string) (string, error) {
	return ConfinePath(baseDir, runID)
}

// InitRun creates the run directory structure and writes run.yaml.
func InitRun(baseDir, runID, runYAML string) error {
	runDir, err := RunPath(baseDir, runID)
	if err != nil {
		return fmt.Errorf("invalid run ID: %w", err)
	}

	if _, err := os.Stat(runDir); err == nil {
		return fmt.Errorf("run directory already exists: %s", runDir)
	}

	if err := os.MkdirAll(runDir, 0o755); err != nil {
		return fmt.Errorf("creating run directory: %w", err)
	}

	for _, sub := range RunSubdirs {
		if err := os.MkdirAll(filepath.Join(runDir, sub), 0o755); err != nil {
			return fmt.Errorf("creating subdirectory %s: %w", sub, err)
		}
	}

	// Write run.yaml atomically.
	if err := WriteFileAtomic(filepath.Join(runDir, "run.yaml"), []byte(runYAML)); err != nil {
		return fmt.Errorf("writing run.yaml: %w", err)
	}

	return nil
}

// WriteFileAtomic writes data to a file using the temp-file-then-rename
// pattern to ensure atomicity. The file is either fully written or not
// present -- never partially written.
func WriteFileAtomic(path string, data []byte) error {
	dir := filepath.Dir(path)

	// Create a temp file in the same directory so rename is atomic
	// (same filesystem).
	tmp, err := os.CreateTemp(dir, ".hypex-tmp-*")
	if err != nil {
		return fmt.Errorf("creating temp file: %w", err)
	}
	tmpName := tmp.Name()

	// Clean up the temp file on any error path.
	success := false
	defer func() {
		if !success {
			os.Remove(tmpName)
		}
	}()

	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return fmt.Errorf("writing temp file: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return fmt.Errorf("syncing temp file: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("closing temp file: %w", err)
	}

	if err := os.Rename(tmpName, path); err != nil {
		return fmt.Errorf("renaming temp file to %s: %w", path, err)
	}

	success = true
	return nil
}
