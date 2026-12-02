package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestStartupFailureSurvivesBeforeWebviewIsReady(t *testing.T) {
	a := &App{}
	a.setStartupError("旧后台占用，必须先退出")
	if s := a.GetStartupStatus(); s.Message != "旧后台占用，必须先退出" || !s.Failed {
		t.Fatalf("late observer lost failure: %+v", s)
	}
	a.setStatus("retrying")
	if s := a.GetStartupStatus(); s.Message != "retrying" || s.Failed {
		t.Fatalf("retry did not clear stale failure: %+v", s)
	}
}

func TestWaitHealthBoundsAServerThatNeverSendsHeaders(t *testing.T) {
	release := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		<-release
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()
	defer close(release)
	done := make(chan error, 1)
	go func() { done <- waitHealth(LocaleZH, srv.URL, 80*time.Millisecond) }()
	select {
	case err := <-done:
		if err == nil || !strings.Contains(err.Error(), "无法连接") {
			t.Fatalf("expected bounded startup error: %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("health probe ignored its deadline while waiting for response headers")
	}
}

func TestWaitHealthRejectsAuthFailureAndNonOctopResponses(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusOK} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(status)
				_, _ = w.Write([]byte(`{"error":{"code":"AUTH_FAILED"}}`))
			}))
			defer srv.Close()
			if err := waitHealth(LocaleEN, srv.URL, 60*time.Millisecond); err == nil {
				t.Fatal("an authentication failure must not be treated as a healthy Octop backend")
			}
		})
	}
}
