package main

import (
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestDesktopLogRetainsNativeAndChildFailures(t *testing.T) {
	path := filepath.Join(t.TempDir(), "用户", "logs", "desktop-startup.log")
	closeLog, err := configureDesktopLogging(path)
	if err != nil {
		t.Fatal(err)
	}
	log.Print("native startup failure")
	fmt.Fprintln(desktopBackendOutput, "child import failure")
	closeLog()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	for _, expected := range []string{"Desktop startup", "native startup failure", "child import failure"} {
		if !strings.Contains(string(data), expected) {
			t.Fatalf("startup log missing %q", expected)
		}
	}
}
