package main

import (
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"time"
)

// A GUI process has no console on Windows. Retain its child output locally.
var desktopBackendOutput io.Writer = io.Discard

func initializeDesktopLogging() func() {
	if runtime.GOOS != "windows" {
		return func() {}
	}
	closeLog, err := configureDesktopLogging(filepath.Join(octopHome(), "logs", "desktop-startup.log"))
	if err != nil {
		log.Printf("Desktop startup log unavailable: %v", err)
		return func() {}
	}
	return closeLog
}

func configureDesktopLogging(path string) (func(), error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	oldOutput, oldBackend := log.Writer(), desktopBackendOutput
	log.SetOutput(f)
	desktopBackendOutput = f
	fmt.Fprintf(f, "\nDesktop startup %s pid=%d platform=%s/%s\n", time.Now().UTC().Format(time.RFC3339), os.Getpid(), runtime.GOOS, runtime.GOARCH)
	return func() {
		log.SetOutput(oldOutput)
		desktopBackendOutput = oldBackend
		_ = f.Close()
	}, nil
}
