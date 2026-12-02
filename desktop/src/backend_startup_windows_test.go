//go:build windows

package main

import (
	"encoding/json"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestPackagedWindowsBackendWithUnicodeHomeAndNoConsole(t *testing.T) {
	root := os.Getenv("OCTOP_DESKTOP_NATIVE_SMOKE_ROOT")
	if root == "" {
		t.Skip("requires the CI packaged Windows runtime")
	}
	home := filepath.Join(t.TempDir(), "中文用户", "Octop数据")
	t.Setenv("OCTOP_HOME", home)
	t.Setenv("OCTOP_BIND_HOST", "127.0.0.1")
	t.Setenv("PYTHONUTF8", "0")
	t.Setenv("PYTHONIOENCODING", "ascii")
	closeLog, err := configureDesktopLogging(filepath.Join(home, "logs", "desktop-startup.log"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeLog)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	_ = listener.Close()
	cmd, err := startOctop(root, port)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { stopOctop(cmd); _ = cmd.Wait() })
	for _, wanted := range []string{"PYTHONUTF8=1", "PYTHONIOENCODING=utf-8"} {
		found := false
		for _, value := range cmd.Env {
			if value == wanted {
				found = true
			}
		}
		if !found {
			t.Fatalf("GUI backend did not override inherited encoding: %s", wanted)
		}
	}
	base := dashboardURL("127.0.0.1", port)
	if err := waitHealth(LocaleEN, base, 90*time.Second); err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Timeout: 5 * time.Second}
	response, err := client.Get(strings.TrimRight(base, "/") + "/api/health")
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	var health struct {
		OK      bool   `json:"ok"`
		Release string `json:"custom_release"`
	}
	if err := json.NewDecoder(response.Body).Decode(&health); err != nil || !health.OK || health.Release != os.Getenv("OCTOP_DESKTOP_NATIVE_SMOKE_VERSION") {
		t.Fatalf("unexpected packaged backend identity: %+v (decode error %v)", health, err)
	}
}
