package clientupdate

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"time"
)

const (
	DefaultMaxRetainedJobs = 1
	DefaultMaxJobAge       = 7 * 24 * time.Hour
	orphanJobGraceAge      = time.Hour
)

// processAliveCheck is overridden in tests to avoid spawning real processes.
var processAliveCheck = ProcessAlive

type CleanupOptions struct {
	Now          time.Time
	KeepJobID    string
	CurrentJobID string
	MaxRetained  int
	MaxAge       time.Duration
}

type CleanupReport struct {
	TrimmedJobs int
	RemovedJobs int
	Errors      int
}

type activeJobState struct {
	JobID     string `json:"job_id"`
	HelperPID int    `json:"helper_pid"`
}

type jobCleanupMeta struct {
	ID        string  `json:"id"`
	Phase     string  `json:"phase"`
	ErrorCode *string `json:"error_code"`
}

type terminalJobEntry struct {
	id              string
	dir             string
	mtime           time.Time
	protected       bool
	isCurrentHelper bool
}

func isTerminalCleanupPhase(phase string, errorCode *string) bool {
	switch phase {
	case "accepted", "rolled_back", "cancelled":
		return true
	case "failed":
		return errorCode == nil || *errorCode != "CLIENT_UPDATE_RECOVERY_REQUIRED"
	default:
		return false
	}
}

func readActiveJob(updatesDir string) (active activeJobState, exists bool, unreadable bool) {
	path := filepath.Join(updatesDir, "active.json")
	info, err := os.Lstat(path)
	if err != nil {
		if os.IsNotExist(err) {
			return active, false, false
		}
		return active, true, true
	}
	if !info.Mode().IsRegular() || info.Size() > 1000000 {
		return active, true, true
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return active, true, true
	}
	if err := json.Unmarshal(data, &active); err != nil || !jobIDPattern.MatchString(active.JobID) {
		return activeJobState{}, true, true
	}
	return active, true, false
}

func readJobCleanupMeta(dir, id string) (meta jobCleanupMeta, mtime time.Time, missing bool, ok bool) {
	path := filepath.Join(dir, "job.json")
	info, err := os.Lstat(path)
	if err != nil {
		if os.IsNotExist(err) {
			return meta, time.Time{}, true, false
		}
		return meta, time.Time{}, false, false
	}
	if !info.Mode().IsRegular() || info.Size() > 1000000 {
		return meta, time.Time{}, false, false
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return meta, time.Time{}, false, false
	}
	if err := json.Unmarshal(data, &meta); err != nil || meta.ID != id {
		return meta, time.Time{}, false, false
	}
	return meta, info.ModTime(), false, true
}

func removeTreeBestEffort(target string) error {
	err := os.RemoveAll(target)
	if err == nil || os.IsNotExist(err) {
		return nil
	}
	// Make nested read-only files/directories inside target removable (e.g. .git/objects).
	_ = filepath.WalkDir(target, func(path string, entry os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return nil
		}
		info, lstatErr := os.Lstat(path)
		if lstatErr != nil || info.Mode()&os.ModeSymlink != 0 {
			return nil
		}
		if info.IsDir() {
			_ = os.Chmod(path, info.Mode().Perm()|0700)
		} else if info.Mode().IsRegular() {
			_ = os.Chmod(path, info.Mode().Perm()|0600)
		}
		return nil
	})
	err = os.RemoveAll(target)
	if os.IsNotExist(err) {
		return nil
	}
	return err
}

func trimTerminalJobDir(dir string, skipHelperBinaries bool) (trimmed bool, errCount int) {
	files := []string{"payload.zip", "payload.part"}
	if !skipHelperBinaries {
		files = append(files, "client-updater", "client-updater.exe", "Dora-updater", "Dora-updater.exe")
	}
	for _, name := range files {
		path := filepath.Join(dir, name)
		if _, err := os.Lstat(path); err != nil {
			if !os.IsNotExist(err) {
				errCount++
			}
			continue
		}
		if err := os.Remove(path); err != nil {
			if !os.IsNotExist(err) {
				errCount++
			}
			continue
		}
		trimmed = true
	}
	backup := filepath.Join(dir, "backup")
	if info, err := os.Lstat(backup); err == nil {
		var rmErr error
		if info.Mode()&os.ModeSymlink != 0 {
			rmErr = os.Remove(backup)
		} else {
			rmErr = removeTreeBestEffort(backup)
		}
		if rmErr != nil {
			errCount++
		} else {
			trimmed = true
		}
	} else if !os.IsNotExist(err) {
		errCount++
	}
	return trimmed, errCount
}

// CleanupJobs reclaims disk space from terminal update jobs while preserving
// active.json references, in-flight/recovery jobs, and recent job.json metadata.
// All filesystem errors are best-effort and never block updates or startup.
func CleanupJobs(home string, opts CleanupOptions) CleanupReport {
	var report CleanupReport
	if home == "" {
		return report
	}
	now := opts.Now
	if now.IsZero() {
		now = time.Now()
	}
	maxRetained := opts.MaxRetained
	if maxRetained <= 0 {
		maxRetained = DefaultMaxRetainedJobs
	}
	maxAge := opts.MaxAge
	if maxAge <= 0 {
		maxAge = DefaultMaxJobAge
	}
	cleanHome := filepath.Clean(home)
	updatesDir := filepath.Join(cleanHome, "client-updates")
	jobsDir := filepath.Join(updatesDir, "jobs")
	for _, dir := range []string{updatesDir, jobsDir} {
		info, err := os.Lstat(dir)
		if err != nil {
			if !os.IsNotExist(err) {
				report.Errors++
			}
			return report
		}
		if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
			return report
		}
	}

	active, _, activeUnreadable := readActiveJob(updatesDir)
	activeJobID := active.JobID
	activeHelperAlive := activeJobID != "" && activeJobID != opts.CurrentJobID && active.HelperPID > 0 && processAliveCheck(active.HelperPID)

	entries, err := os.ReadDir(jobsDir)
	if err != nil {
		report.Errors++
		return report
	}

	var terminal []terminalJobEntry
	for _, entry := range entries {
		name := entry.Name()
		if !jobIDPattern.MatchString(name) {
			continue
		}
		dir := filepath.Join(jobsDir, name)
		info, lstatErr := os.Lstat(dir)
		if lstatErr != nil {
			if !os.IsNotExist(lstatErr) {
				report.Errors++
			}
			continue
		}
		if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
			continue
		}
		if name == activeJobID && activeHelperAlive {
			continue
		}
		protected := name == activeJobID || name == opts.KeepJobID || name == opts.CurrentJobID
		meta, mtime, missing, ok := readJobCleanupMeta(dir, name)
		if missing {
			if !protected && !activeUnreadable && now.Sub(info.ModTime()) >= orphanJobGraceAge {
				if err := removeTreeBestEffort(dir); err != nil {
					report.Errors++
				} else {
					report.RemovedJobs++
				}
			}
			continue
		}
		if !ok || !isTerminalCleanupPhase(meta.Phase, meta.ErrorCode) {
			continue
		}
		terminal = append(terminal, terminalJobEntry{
			id:              name,
			dir:             dir,
			mtime:           mtime,
			protected:       protected,
			isCurrentHelper: name == opts.CurrentJobID,
		})
	}

	sort.Slice(terminal, func(i, j int) bool {
		if !terminal[i].mtime.Equal(terminal[j].mtime) {
			return terminal[i].mtime.After(terminal[j].mtime)
		}
		return terminal[i].id > terminal[j].id
	})

	retained := 0
	for _, item := range terminal {
		if item.protected {
			retained++
		}
	}
	for _, item := range terminal {
		keep := item.protected
		if !keep && now.Sub(item.mtime) <= maxAge && retained < maxRetained {
			keep = true
			retained++
		}
		if keep {
			trimmed, errCount := trimTerminalJobDir(item.dir, item.isCurrentHelper)
			report.Errors += errCount
			if trimmed {
				report.TrimmedJobs++
			}
			continue
		}
		if err := removeTreeBestEffort(item.dir); err != nil {
			report.Errors++
		} else {
			report.RemovedJobs++
		}
	}
	return report
}
