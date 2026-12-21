package clientupdate

import (
	"archive/zip"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func writeCleanupJobFixture(
	t *testing.T,
	home, id, phase string,
	errorCode *string,
	mtime time.Time,
	withArtifacts bool,
) string {
	t.Helper()
	dir, err := JobDir(home, id)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	payload := map[string]any{
		"schema_version": 1,
		"id":             id,
		"phase":          phase,
		"error_code":     errorCode,
	}
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	jobPath := filepath.Join(dir, "job.json")
	if err := os.WriteFile(jobPath, raw, 0600); err != nil {
		t.Fatal(err)
	}
	if withArtifacts {
		writeTestFile(t, filepath.Join(dir, "payload.zip"), "zip-bytes")
		writeTestFile(t, filepath.Join(dir, "payload.part"), "part-bytes")
		writeTestFile(t, filepath.Join(dir, "backup", "data", "octop.db"), "db-bytes")
		writeTestFile(t, filepath.Join(dir, "backup", "program", "OctopCustom"), "app-bytes")
		writeTestFile(t, filepath.Join(dir, "client-updater"), "helper-bytes")
	}
	if err := os.Chtimes(jobPath, mtime, mtime); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestCleanupJobsTrimsAcceptedAndDeletesExpiredOldJobs(t *testing.T) {
	home := t.TempDir()
	now := time.Date(2026, 12, 22, 12, 0, 0, 0, time.UTC)
	prevAlive := processAliveCheck
	processAliveCheck = func(int) bool { return false }
	t.Cleanup(func() { processAliveCheck = prevAlive })

	newestID := strings.Repeat("a", 32)
	secondID := strings.Repeat("b", 32)
	expiredID := strings.Repeat("c", 32)
	rolledBackID := strings.Repeat("d", 32)
	failedCode := "CLIENT_UPDATE_FAILED"
	failedID := strings.Repeat("e", 32)

	newestDir := writeCleanupJobFixture(t, home, newestID, "accepted", nil, now.Add(-10*time.Minute), true)
	secondDir := writeCleanupJobFixture(t, home, secondID, "accepted", nil, now.Add(-2*time.Hour), true)
	expiredDir := writeCleanupJobFixture(t, home, expiredID, "cancelled", nil, now.Add(-9*24*time.Hour), true)
	rolledBackDir := writeCleanupJobFixture(t, home, rolledBackID, "rolled_back", nil, now.Add(-3*time.Hour), true)
	failedDir := writeCleanupJobFixture(t, home, failedID, "failed", &failedCode, now.Add(-4*time.Hour), true)

	activeRaw, _ := json.Marshal(map[string]any{"job_id": newestID, "helper_pid": 99999})
	writeTestFile(t, filepath.Join(home, "client-updates", "active.json"), string(activeRaw))

	report := CleanupJobs(home, CleanupOptions{Now: now})
	if report.Errors != 0 {
		t.Fatalf("unexpected cleanup errors: %+v", report)
	}
	if report.TrimmedJobs != 1 || report.RemovedJobs != 4 {
		t.Fatalf("unexpected report: %+v, want trimmed=1 removed=4", report)
	}
	// Newest accepted job retains job.json only; heavy artifacts are removed.
	if _, err := os.Stat(filepath.Join(newestDir, "job.json")); err != nil {
		t.Fatalf("expected newest job.json to be kept: %v", err)
	}
	for _, removed := range []string{"payload.zip", "payload.part", "backup", "client-updater"} {
		if _, err := os.Stat(filepath.Join(newestDir, removed)); !os.IsNotExist(err) {
			t.Fatalf("expected %s to be cleaned from accepted job", removed)
		}
	}
	// Older terminal jobs are completely removed.
	for _, oldDir := range []string{secondDir, expiredDir, rolledBackDir, failedDir} {
		if _, err := os.Stat(oldDir); !os.IsNotExist(err) {
			t.Fatalf("expected old job dir %s to be deleted", oldDir)
		}
	}

	// Non-active terminal job older than 7 days is also removed even if it is the only one.
	aloneHome := t.TempDir()
	staleDir := writeCleanupJobFixture(t, aloneHome, expiredID, "accepted", nil, now.Add(-8*24*time.Hour), true)
	staleReport := CleanupJobs(aloneHome, CleanupOptions{Now: now})
	if staleReport.RemovedJobs != 1 {
		t.Fatalf("expected stale >7d job to be deleted: %+v", staleReport)
	}
	if _, err := os.Stat(staleDir); !os.IsNotExist(err) {
		t.Fatalf("expected stale dir %s to be removed", staleDir)
	}
}

func TestCleanupJobsStrictlySkipsActiveLiveHelperAndNonTerminalJobs(t *testing.T) {
	home := t.TempDir()
	now := time.Date(2026, 12, 22, 12, 0, 0, 0, time.UTC)
	const livePID = 424242
	prevAlive := processAliveCheck
	processAliveCheck = func(pid int) bool { return pid == livePID }
	t.Cleanup(func() { processAliveCheck = prevAlive })

	activeID := strings.Repeat("1", 32)
	activeDir := writeCleanupJobFixture(t, home, activeID, "accepted", nil, now.Add(-10*24*time.Hour), true)
	activeRaw, _ := json.Marshal(map[string]any{"job_id": activeID, "helper_pid": livePID})
	writeTestFile(t, filepath.Join(home, "client-updates", "active.json"), string(activeRaw))

	recoveryCode := "CLIENT_UPDATE_RECOVERY_REQUIRED"
	protectedPhases := []struct {
		id    string
		phase string
		code  *string
	}{
		{strings.Repeat("2", 32), "downloading", nil},
		{strings.Repeat("3", 32), "downloaded", nil},
		{strings.Repeat("4", 32), "waiting_idle", nil},
		{strings.Repeat("5", 32), "applying", nil},
		{strings.Repeat("6", 32), "backing_up", nil},
		{strings.Repeat("7", 32), "ready_to_swap", nil},
		{strings.Repeat("8", 32), "installing", nil},
		{strings.Repeat("9", 32), "starting", nil},
		{strings.Repeat("a", 32), "candidate_ready", nil},
		{strings.Repeat("b", 32), "rolling_back", nil},
		{strings.Repeat("c", 32), "failed", &recoveryCode},
	}
	dirs := make([]string, 0, len(protectedPhases))
	for _, tc := range protectedPhases {
		// Even if old (>7 days), non-terminal / recovery jobs must never be touched.
		dirs = append(dirs, writeCleanupJobFixture(t, home, tc.id, tc.phase, tc.code, now.Add(-14*24*time.Hour), true))
	}

	// Young orphan directory (without job.json yet) must be skipped.
	youngOrphan := filepath.Join(home, "client-updates", "jobs", strings.Repeat("d", 32))
	if err := os.MkdirAll(youngOrphan, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(youngOrphan, now.Add(-5*time.Minute), now.Add(-5*time.Minute)); err != nil {
		t.Fatal(err)
	}

	report := CleanupJobs(home, CleanupOptions{Now: now})
	if report.TrimmedJobs != 0 || report.RemovedJobs != 0 || report.Errors != 0 {
		t.Fatalf("expected nothing cleaned, got %+v", report)
	}
	// Active job with live helper must still have its payload and backup intact.
	for _, keep := range []string{"job.json", "payload.zip", "backup/data/octop.db"} {
		if _, err := os.Stat(filepath.Join(activeDir, filepath.FromSlash(keep))); err != nil {
			t.Fatalf("active live helper artifact missing (%s): %v", keep, err)
		}
	}
	for _, dir := range dirs {
		for _, keep := range []string{"job.json", "payload.zip", "backup/data/octop.db"} {
			if _, err := os.Stat(filepath.Join(dir, filepath.FromSlash(keep))); err != nil {
				t.Fatalf("non-terminal job artifact missing (%s/%s): %v", dir, keep, err)
			}
		}
	}
	if _, err := os.Stat(youngOrphan); err != nil {
		t.Fatalf("young orphan dir should not be removed: %v", err)
	}
}

func TestCleanupJobsSkipsSymlinksAndHandlesMissingOrReadOnlyDirs(t *testing.T) {
	// Missing client-updates dir is a clean no-op.
	emptyHome := t.TempDir()
	report := CleanupJobs(emptyHome, CleanupOptions{})
	if report != (CleanupReport{}) {
		t.Fatalf("expected empty report for missing dir, got %+v", report)
	}

	// Symlinked job dir must never be traversed or deleted.
	home := t.TempDir()
	outside := t.TempDir()
	writeTestFile(t, filepath.Join(outside, "sentinel.txt"), "keep")
	jobsDir := filepath.Join(home, "client-updates", "jobs")
	if err := os.MkdirAll(jobsDir, 0700); err != nil {
		t.Fatal(err)
	}
	linkedID := strings.Repeat("f", 32)
	if err := os.Symlink(outside, filepath.Join(jobsDir, linkedID)); err == nil {
		_ = CleanupJobs(home, CleanupOptions{Now: time.Now().Add(30 * 24 * time.Hour)})
		if _, err := os.Stat(filepath.Join(outside, "sentinel.txt")); err != nil {
			t.Fatalf("symlink target was modified: %v", err)
		}
	}

	// Permission error on parent jobs dir must not panic or fail callers.
	if runtime.GOOS != "windows" && os.Geteuid() != 0 {
		permHome := t.TempDir()
		now := time.Now()
		id1 := strings.Repeat("1", 32)
		id2 := strings.Repeat("2", 32)
		writeCleanupJobFixture(t, permHome, id1, "accepted", nil, now.Add(-1*time.Hour), true)
		writeCleanupJobFixture(t, permHome, id2, "accepted", nil, now.Add(-2*time.Hour), true)
		permJobsDir := filepath.Join(permHome, "client-updates", "jobs")
		if err := os.Chmod(permJobsDir, 0500); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(permJobsDir, 0700) })

		permReport := CleanupJobs(permHome, CleanupOptions{Now: now})
		// Removal of id2 from read-only jobs/ fails gracefully and records error without crashing.
		if permReport.Errors == 0 {
			t.Fatalf("expected permission error to be counted, got %+v", permReport)
		}
		if err := os.Chmod(permJobsDir, 0700); err != nil {
			t.Fatal(err)
		}
	}
}

func TestBackupSlimmingExcludesCachesAndPreservesUserDataWithCoWIsolation(t *testing.T) {
	home := t.TempDir()
	snapshot := filepath.Join(t.TempDir(), "snapshot")

	// User data that must survive backup & restore untouched.
	writeTestFile(t, filepath.Join(home, "octop.db"), "original-sqlite-bytes-0123456789")
	writeTestFile(t, filepath.Join(home, "agents", "9EZGCC", ".octop", "memory.sqlite"), "memory-db-content")
	writeTestFile(t, filepath.Join(home, "agents", "9EZGCC", "generated", "reel", "frame.png"), "user-generated-asset")
	writeTestFile(t, filepath.Join(home, "skill-packages", "demo", "SKILL.md"), "installed-skill")
	// Rebuildable caches that should be excluded from backup.
	writeTestFile(t, filepath.Join(home, "agents", "9EZGCC", "__pycache__", "mod.cpython-312.pyc"), "bytecode")
	writeTestFile(t, filepath.Join(home, "agents", "9EZGCC", ".pytest_cache", "README.md"), "cache")
	writeTestFile(t, filepath.Join(home, "agents", "9EZGCC", ".mypy_cache", "state.json"), "cache")
	writeTestFile(t, filepath.Join(home, "agents", "9EZGCC", ".ruff_cache", "state.json"), "cache")
	writeTestFile(t, filepath.Join(home, "agents", "9EZGCC", ".DS_Store"), "finder")
	writeTestFile(t, filepath.Join(home, "agents", "9EZGCC", "Thumbs.db"), "explorer")

	if err := CopyTree(home, snapshot, DataExcluded); err != nil {
		t.Fatal(err)
	}

	// Verify rebuildable caches were excluded.
	for _, excluded := range []string{
		"agents/9EZGCC/__pycache__",
		"agents/9EZGCC/.pytest_cache",
		"agents/9EZGCC/.mypy_cache",
		"agents/9EZGCC/.ruff_cache",
		"agents/9EZGCC/.DS_Store",
		"agents/9EZGCC/Thumbs.db",
	} {
		if _, err := os.Stat(filepath.Join(snapshot, filepath.FromSlash(excluded))); !os.IsNotExist(err) {
			t.Fatalf("expected cache %s to be excluded from snapshot", excluded)
		}
	}

	// Mutate original octop.db IN-PLACE (simulating SQLite in-place page writes)
	// to prove CoW clone does not share mutable inode data like hard links would.
	dbFile, err := os.OpenFile(filepath.Join(home, "octop.db"), os.O_RDWR, 0600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dbFile.WriteAt([]byte("CORRUPTED"), 0); err != nil {
		dbFile.Close()
		t.Fatal(err)
	}
	dbFile.Close()

	snapBytes, err := os.ReadFile(filepath.Join(snapshot, "octop.db"))
	if err != nil || string(snapBytes) != "original-sqlite-bytes-0123456789" {
		t.Fatalf("in-place mutation polluted backup snapshot: got %q, err %v", string(snapBytes), err)
	}

	// Mutate backup copy of memory.sqlite in-place and confirm original is unaffected.
	memSnap, err := os.OpenFile(filepath.Join(snapshot, "agents", "9EZGCC", ".octop", "memory.sqlite"), os.O_RDWR, 0600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := memSnap.WriteAt([]byte("ALT"), 0); err != nil {
		memSnap.Close()
		t.Fatal(err)
	}
	memSnap.Close()

	origMem, err := os.ReadFile(filepath.Join(home, "agents", "9EZGCC", ".octop", "memory.sqlite"))
	if err != nil || string(origMem) != "memory-db-content" {
		t.Fatalf("backup mutation polluted original file: got %q, err %v", string(origMem), err)
	}

	// Restore original snapshot content of memory.sqlite and test full RestoreData.
	writeTestFile(t, filepath.Join(snapshot, "agents", "9EZGCC", ".octop", "memory.sqlite"), "memory-db-content")
	if err := RestoreData(snapshot, home); err != nil {
		t.Fatal(err)
	}
	for rel, want := range map[string]string{
		"octop.db":                               "original-sqlite-bytes-0123456789",
		"agents/9EZGCC/.octop/memory.sqlite":     "memory-db-content",
		"agents/9EZGCC/generated/reel/frame.png": "user-generated-asset",
		"skill-packages/demo/SKILL.md":           "installed-skill",
	} {
		got, err := os.ReadFile(filepath.Join(home, filepath.FromSlash(rel)))
		if err != nil || string(got) != want {
			t.Fatalf("restored %s = %q (err=%v), want %q", rel, string(got), err, want)
		}
	}
}

func TestInstallAcceptedCleansPayloadBackupStageAndOldJobs(t *testing.T) {
	if runtime.GOOS != "darwin" {
		t.Skip("darwin bundle acceptance flow")
	}
	home := t.TempDir()
	parent := t.TempDir()
	app := filepath.Join(parent, "OctopCustom.app")
	stageSource := filepath.Join(t.TempDir(), "OctopCustom.app")
	platform := HostPlatform()
	previousVersion := "1.0.3b3.post2026122101"
	version := "1.0.3b3.post2026122201"
	authority := "https://company.example"

	binary, err := os.ReadFile("/usr/bin/true")
	if err != nil {
		t.Fatal(err)
	}
	for _, root := range []string{app, stageSource} {
		for _, name := range []string{Executable(root, platform), Helper(root, platform)} {
			if err = os.MkdirAll(filepath.Dir(name), 0755); err != nil {
				t.Fatal(err)
			}
			if err = os.WriteFile(name, binary, 0755); err != nil {
				t.Fatal(err)
			}
		}
		meta, _ := json.Marshal(Build{Product: Product, Protocol: 1, Version: version, Authority: authority})
		writeTestFile(t, BuildFile(root, platform), string(meta))
		writeTestFile(t, filepath.Join(root, "Contents/Info.plist"), `<?xml version="1.0"?><plist version="1.0"><dict><key>CFBundleIdentifier</key><string>com.chaoyangrao.octopcustom</string><key>CFBundleExecutable</key><string>OctopCustom</string><key>CFBundlePackageType</key><string>APPL</string></dict></plist>`)
	}
	if out, err := exec.Command("/usr/bin/codesign", "--force", "--deep", "--sign", "-", stageSource).CombinedOutput(); err != nil {
		t.Fatalf("codesign: %v: %s", err, out)
	}

	// Pre-populate an old accepted job (should be deleted) and an in-flight waiting_idle job (must survive).
	oldAcceptedID := strings.Repeat("1", 32)
	oldAcceptedDir := writeCleanupJobFixture(t, home, oldAcceptedID, "accepted", nil, time.Now().Add(-2*time.Hour), true)
	waitingID := strings.Repeat("2", 32)
	waitingDir := writeCleanupJobFixture(t, home, waitingID, "waiting_idle", nil, time.Now().Add(-10*24*time.Hour), true)

	id := strings.Repeat("3", 32)
	directory, _ := JobDir(home, id)
	if err := os.MkdirAll(directory, 0700); err != nil {
		t.Fatal(err)
	}
	payload := filepath.Join(directory, "payload.zip")
	file, err := os.Create(payload)
	if err != nil {
		t.Fatal(err)
	}
	archive := zip.NewWriter(file)
	err = filepath.WalkDir(stageSource, func(path string, entry os.DirEntry, walkErr error) error {
		if walkErr != nil || entry.IsDir() {
			return walkErr
		}
		relative, _ := filepath.Rel(filepath.Dir(stageSource), path)
		info, _ := entry.Info()
		header, _ := zip.FileInfoHeader(info)
		header.Name = filepath.ToSlash(relative)
		writer, createErr := archive.CreateHeader(header)
		if createErr != nil {
			return createErr
		}
		data, readErr := os.ReadFile(path)
		if readErr != nil {
			return readErr
		}
		_, writeErr := writer.Write(data)
		return writeErr
	})
	if err != nil {
		t.Fatal(err)
	}
	archive.Close()
	file.Close()

	digest, size, err := HashFile(payload)
	if err != nil {
		t.Fatal(err)
	}
	envelope, _ := signedFixture(t)
	raw, _ := base64.StdEncoding.DecodeString(envelope.Payload)
	var release Release
	_ = json.Unmarshal(raw, &release)
	release.Version = version
	for index := range release.Packages {
		item := &release.Packages[index]
		item.Filename = "OctopCustom-update-" + item.Platform + "-" + version + ".zip"
		item.URL = "https://github.com/" + Repository + "/releases/download/" + release.Tag + "/" + item.Filename
		if item.Platform == platform {
			item.SHA256 = digest
			item.Size = size
		}
	}
	public, private, _ := ed25519.GenerateKey(rand.Reader)
	keyHash := sha256.Sum256(public)
	keyID := hex.EncodeToString(keyHash[:])[:16]
	raw, _ = json.Marshal(release)
	envelope = Envelope{KeyID: keyID, Payload: base64.StdEncoding.EncodeToString(raw), Signature: base64.StdEncoding.EncodeToString(ed25519.Sign(private, raw))}
	pins, _ := json.Marshal(map[string]any{"schema_version": 1, "authorities": map[string]any{authority: map[string]string{keyID: base64.StdEncoding.EncodeToString(public)}}})
	prevTrust := trustJSON
	trustJSON = pins
	t.Cleanup(func() { trustJSON = prevTrust })

	healthServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":                    true,
			"custom_release":        version,
			"client_update_pending": true,
		})
	}))
	defer healthServer.Close()

	writeTestFile(t, filepath.Join(home, "octop.db"), "user-db")
	job := &Job{
		Schema:         1,
		ID:             id,
		DataRoot:       home,
		AppRoot:        app,
		Platform:       platform,
		Owner:          1,
		Subject:        strings.Repeat("a", 64),
		CurrentVersion: previousVersion,
		TargetVersion:  version,
		Revision:       2,
		Phase:          "applying",
		ApprovedAt:     time.Now().Unix(),
		ExpiresAt:      time.Now().Add(time.Minute).Unix(),
		Envelope:       envelope,
	}
	if err := SaveJob(job); err != nil {
		t.Fatal(err)
	}

	installer := Installer{
		Job:   job,
		Build: Build{Product: Product, Version: previousVersion, Authority: authority},
		Launch: func(_ string, _ []string, _ []string) (int, error) {
			// Simulate candidate marking itself ready using current process PID (which is alive).
			current, readErr := ReadJob(home, id)
			if readErr != nil {
				return 0, readErr
			}
			current.CandidatePID = os.Getpid()
			current.CandidateBase = healthServer.URL
			current.Phase = "candidate_ready"
			if saveErr := SaveJob(current); saveErr != nil {
				return 0, saveErr
			}
			return os.Getpid(), nil
		},
		ReadyTimeout: 5 * time.Second,
	}

	if err := installer.Install(context.Background()); err != nil {
		t.Fatalf("Install failed: %v", err)
	}
	if installer.Job.Phase != "accepted" {
		t.Fatalf("phase = %q, want accepted", installer.Job.Phase)
	}
	// Stage directory (swapped old bundle) must be cleaned up.
	_, stage := installer.directories()
	if _, err := os.Stat(stage); !os.IsNotExist(err) {
		t.Fatalf("expected stage dir %s to be removed after acceptance", stage)
	}
	// Current accepted job keeps job.json, cleans payload.zip and backup/.
	if _, err := os.Stat(filepath.Join(directory, "job.json")); err != nil {
		t.Fatalf("accepted job.json missing: %v", err)
	}
	for _, cleaned := range []string{"payload.zip", "backup"} {
		if _, err := os.Stat(filepath.Join(directory, cleaned)); !os.IsNotExist(err) {
			t.Fatalf("expected %s to be cleaned after acceptance", cleaned)
		}
	}
	// Older accepted job was removed; waiting_idle job was strictly preserved.
	if _, err := os.Stat(oldAcceptedDir); !os.IsNotExist(err) {
		t.Fatalf("expected old accepted job %s to be removed", oldAcceptedDir)
	}
	if _, err := os.Stat(filepath.Join(waitingDir, "payload.zip")); err != nil {
		t.Fatalf("waiting_idle job payload was unexpectedly deleted: %v", err)
	}
}
