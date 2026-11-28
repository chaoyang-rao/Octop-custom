package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestClientUpdateReleasedRequiresCanonicalHealthyBackend(t *testing.T) {
	const version = "1.0.3b3.post2026112901"
	ready := `{"ok":true,"custom_release":"` + version + `","client_update_pending":false}`
	for _, test := range []struct {
		name   string
		suffix string
		status int
		body   string
		want   bool
	}{
		{"origin", "", 200, ready, true},
		{"dashboard root slash", "/", 200, ready, true},
		{"still held", "/", 200, `{"ok":true,"custom_release":"` + version + `","client_update_pending":true}`, false},
		{"wrong version", "", 200, `{"ok":true,"custom_release":"old","client_update_pending":false}`, false},
		{"missing pending state", "", 200, `{"ok":true,"custom_release":"` + version + `"}`, false},
		{"unhealthy", "", 200, `{"ok":false,"custom_release":"` + version + `","client_update_pending":false}`, false},
		{"unavailable", "", 503, ready, false},
		{"SPA fallback", "", 200, `<!doctype html><title>Octop</title>`, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/api/health" {
					fmt.Fprint(w, "<!doctype html><title>Octop SPA fallback</title>")
					return
				}
				w.WriteHeader(test.status)
				fmt.Fprint(w, test.body)
			}))
			defer server.Close()
			if got := clientUpdateReleased(server.URL+test.suffix, version); got != test.want {
				t.Fatalf("released=%v, want %v", got, test.want)
			}
		})
	}
}
