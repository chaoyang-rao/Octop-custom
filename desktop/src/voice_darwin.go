//go:build darwin

package main

/*
#cgo LDFLAGS: -framework WebKit -framework AppKit
#include <stdlib.h>
void OctopAttachSpeech(void *window, const char *origin);
*/
import "C"
import (
	"github.com/wailsapp/wails/v3/pkg/application"
	"net/url"
	"unsafe"
)

func attachLocalSpeech(win *application.WebviewWindow, base string) {
	origin, err := url.Parse(base)
	if err != nil || origin.Scheme != "http" || (origin.Hostname() != "127.0.0.1" && origin.Hostname() != "localhost" && origin.Hostname() != "::1") || origin.Port() == "" {
		return
	}
	c := C.CString(base)
	defer C.free(unsafe.Pointer(c))
	application.InvokeSync(func() { C.OctopAttachSpeech(win.NativeWindow(), c) })
}
